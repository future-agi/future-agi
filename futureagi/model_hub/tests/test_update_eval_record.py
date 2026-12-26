from unittest.mock import MagicMock, patch

import pytest

from model_hub.utils.clickhouse import update_eval_record


def test_update_eval_record_raises_when_record_missing():
    """Missing records raise ValueError instead of inserting a UUID-only row."""
    mock_client = MagicMock()
    mock_client.execute_read.return_value = []

    with (
        patch(
            "model_hub.utils.clickhouse.ClickHouseClientSingleton",
            return_value=mock_client,
        ),
        patch(
            "model_hub.utils.clickhouse.get_table_columns",
            return_value=[
                "UUID",
                "EvalResults.Key",
                "EvalResults.Value",
                "EvalResults.DataType",
                "deleted",
            ],
        ),
        pytest.raises(
            ValueError,
            match=r"eval_table has no record with UUID=missing-123",
        ),
    ):
        update_eval_record(
            "eval_table",
            "UUID",
            "missing-123",
            {"score": ("0.9", "float")},
            columns=["UUID"],
        )

    mock_client.execute.assert_not_called()


def test_update_eval_record_merges_and_replaces_existing_record():
    """Existing records are soft-deleted and re-inserted with merged eval values."""
    mock_client = MagicMock()
    mock_client.execute_read.return_value = [
        ("orig-uuid", ["existing"], ["1.0"], ["float"], 0),
    ]

    with (
        patch(
            "model_hub.utils.clickhouse.ClickHouseClientSingleton",
            return_value=mock_client,
        ),
        patch(
            "model_hub.utils.clickhouse.get_table_columns",
            return_value=[
                "UUID",
                "EvalResults.Key",
                "EvalResults.Value",
                "EvalResults.DataType",
                "deleted",
            ],
        ),
    ):
        update_eval_record(
            "eval_table",
            "UUID",
            "orig-uuid",
            {"new_metric": ("0.75", "float")},
            columns=["UUID"],
        )

    assert mock_client.execute.call_count == 2
    delete_sql, delete_params = mock_client.execute.call_args_list[0].args
    assert "UPDATE deleted = 1" in delete_sql
    assert delete_params == {"primary_key_value": "orig-uuid"}

    insert_sql, insert_params = mock_client.execute.call_args_list[1].args
    assert "INSERT INTO eval_table" in insert_sql
    assert insert_params["deleted"] == 0
    assert insert_params["UUID"] != "orig-uuid"
    assert set(insert_params["EvalResults.Key"]) == {"existing", "new_metric"}
