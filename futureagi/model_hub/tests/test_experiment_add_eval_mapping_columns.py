"""add-eval must refuse mapped column ids that are not in the experiment's
snapshot dataset (OME-2650 item 1). No database: Column is mocked."""

from unittest.mock import MagicMock
from uuid import uuid4

from model_hub.views import experiments as experiments_view


def _patch_columns(monkeypatch, live_ids):
    column = MagicMock()
    column.objects.filter.return_value.values_list.return_value = list(live_ids)
    monkeypatch.setattr(experiments_view, "Column", column)
    return column


def test_source_dataset_column_ids_are_reported(monkeypatch):
    snapshot_col, source_col = str(uuid4()), str(uuid4())
    column = _patch_columns(monkeypatch, [snapshot_col])

    missing = experiments_view._mapping_column_ids_missing_from_dataset(
        {"input": snapshot_col, "output": source_col}, "snapshot-ds"
    )

    assert missing == [source_col]
    kwargs = column.objects.filter.call_args.kwargs
    assert kwargs["dataset_id"] == "snapshot-ds"
    assert kwargs["deleted"] is False
    assert kwargs["id__in"] == {snapshot_col, source_col}


def test_special_values_names_paths_and_lists(monkeypatch):
    live, gone = str(uuid4()), str(uuid4())
    _patch_columns(monkeypatch, [live])

    missing = experiments_view._mapping_column_ids_missing_from_dataset(
        {
            "a": "output",
            "b": "prompt_chain",
            "c": "input",
            "d": f"{live}.nested.key",
            "e": [f"{gone}[0]", ""],
            "f": None,
        },
        "snapshot-ds",
    )

    assert missing == [gone]


def test_no_column_id_refs_skips_the_query(monkeypatch):
    column = _patch_columns(monkeypatch, [])

    assert (
        experiments_view._mapping_column_ids_missing_from_dataset(
            {"a": "output", "b": "input"}, "snapshot-ds"
        )
        == []
    )
    assert experiments_view._mapping_column_ids_missing_from_dataset(None, "x") == []
    column.objects.filter.assert_not_called()
