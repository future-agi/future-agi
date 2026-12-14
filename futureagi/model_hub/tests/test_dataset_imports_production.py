"""OME-1508: importing production sessions and traces. Text columns get the
text of a one-key wrapper object, previews carry the session / trace id, rows
record it in their metadata, a re-import skips what the dataset already holds,
and a new dataset can be created from sessions or traces."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.exceptions import ValidationError

from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    ModelTypes,
    SourceChoices,
)
from model_hub.models.develop_dataset import Column, Dataset, Row
from model_hub.serializers.dataset_imports import ImportRequestSerializer
from model_hub.services import dataset_imports
from model_hub.services.dataset_imports import (
    map_rows,
    skip_duplicates,
    source_items,
    source_metadata,
    unwrap_text,
    write_rows,
)

PROJECT = "11111111-1111-1111-1111-111111111111"


def _col(name, data_type="text"):
    return SimpleNamespace(name=name, data_type=data_type)


def _sessions(**extra):
    return {"source": {"kind": "sessions"}, "expected": "empty", **extra}


# ---- (b) unwrap ---------------------------------------------------------------


def test_session_turn_input_wrapper_becomes_text_in_a_text_column():
    rows = [
        {
            "session_id": "s-1",
            "turns": [{"input": {"input": "Where is my order?"}, "output": "Shipped"}],
        }
    ]
    [record] = map_rows(rows, [_col("input"), _col("output")], _sessions())
    assert record == {"input": "Where is my order?", "output": "Shipped"}


def test_structured_input_stays_an_object_in_a_json_column():
    structured = {"input": "hi", "locale": "en"}
    rows = [{"session_id": "s-1", "turns": [{"input": structured, "output": None}]}]
    [record] = map_rows(rows, [_col("input", "json")], _sessions())
    assert record["input"] == structured


def test_non_unwrappable_object_in_a_text_column_is_serialised_as_before():
    rows = [{"session_id": "s-1", "turns": [{"input": {"a": 1, "b": 2}}]}]
    [record] = map_rows(rows, [_col("input")], _sessions())
    assert record["input"] == '{"a": 1, "b": 2}'


def test_trace_output_wrapper_unwraps_only_with_an_output_key():
    data = {"source": {"kind": "traces"}, "expected": "empty"}
    rows = [{"input": {"prompt": "Hi"}, "output": {"answer": "Hello"}}]
    [record] = map_rows(rows, [_col("input"), _col("output")], data)
    assert record == {"input": "Hi", "output": "Hello"}
    assert unwrap_text({"answer": "x"}, "input") == {"answer": "x"}
    assert unwrap_text({"input": 3}, "input") == {"input": 3}
    assert unwrap_text({"question": "q"}, "question") == "q"


def test_dataset_sources_are_not_unwrapped():
    data = {"source": {"kind": "dataset"}, "expected": "empty"}
    with pytest.raises(ValidationError):
        map_rows([{"input": {"input": "x"}}], [_col("input")], data)


# ---- (c) preview ids and row metadata ----------------------------------------


def test_preview_items_carry_session_and_trace_ids():
    raw = [{"session_id": "s-1", "turns": []}, {"trace_id": "t-9", "session_id": None}]
    items = source_items(raw, [{}, {}], "traces")
    assert items[0]["session_id"] == "s-1" and "trace_id" not in items[0]
    assert items[1]["trace_id"] == "t-9" and "session_id" not in items[1]
    assert "session_id" not in source_items(raw, [{}, {}], "dataset")[0]


def test_source_metadata_names_the_session_and_trace():
    assert source_metadata({"session_id": "s-1", "trace_id": "t-1"}) == {
        "source_session_id": "s-1",
        "source_trace_id": "t-1",
        "metadata": {},
    }
    assert source_metadata({"cells": {}}) == {}


# ---- (a)/(d) serializer ------------------------------------------------------


@pytest.mark.parametrize("kind", ["sessions", "traces"])
def test_serializer_accepts_a_new_target_for_a_production_source(kind):
    dedupe = {"sessions": "source_session_id", "traces": "source_trace_id"}[kind]
    serializer = ImportRequestSerializer(
        data={
            "source": {"kind": kind, "project_id": PROJECT},
            "target": {"new": {"name": "From prod", "kind": "rows"}},
            "dedupe": dedupe,
        }
    )
    assert serializer.is_valid(), serializer.errors


def test_serializer_keeps_matching_on_existing_datasets_and_dedupe_per_kind():
    wrong = ImportRequestSerializer(
        data={
            "source": {"kind": "sessions", "project_id": PROJECT},
            "target": {"dataset_id": PROJECT},
            "dedupe": "source_trace_id",
        }
    )
    assert not wrong.is_valid()
    generate_new = ImportRequestSerializer(
        data={
            "source": {"kind": "generate", "basis": "description", "n": 1},
            "target": {"new": {"name": "x", "kind": "rows"}},
        }
    )
    assert not generate_new.is_valid()


# ---- (d) dedupe ----------------------------------------------------------------


def test_skip_duplicates_without_a_dataset_drops_only_repeats_in_the_batch():
    items = [
        {"temp_id": "0", "session_id": "s-1"},
        {"temp_id": "1", "session_id": "s-1"},
        {"temp_id": "2", "session_id": "s-2"},
    ]
    kept, skipped = skip_duplicates(None, items, "source_session_id")
    assert [i["temp_id"] for i in kept] == ["0", "2"]
    assert skipped == [{"temp_id": "1", "session_id": "s-1"}]
    assert skip_duplicates(None, items, "none") == (items, [])


def _dataset(organization, workspace, user):
    return Dataset.objects.create(
        name="Prod sessions",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
        model_type=ModelTypes.GENERATIVE_LLM.value,
        column_order=[],
        column_config={},
    )


@pytest.mark.django_db
def test_reimporting_the_same_session_skips_one_duplicate(
    organization, workspace, user
):
    dataset = _dataset(organization, workspace, user)
    column = Column.objects.create(
        name="input",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
    )
    rows = [{"session_id": "s-1", "turns": [{"input": {"input": "Hi"}}]}]
    data = _sessions(dedupe="source_session_id")
    items = source_items(rows, map_rows(rows, [column], data), "sessions")
    first, skipped = skip_duplicates(dataset, items, "source_session_id")
    assert len(first) == 1 and skipped == []
    [row] = write_rows(dataset, first, [column])
    row.refresh_from_db()
    assert row.metadata["source_session_id"] == "s-1"
    assert row.cell_set.get().value == "Hi"

    again, skipped = skip_duplicates(dataset, items, "source_session_id")
    assert again == [] and skipped == [{"temp_id": "0", "session_id": "s-1"}]
    assert Row.objects.filter(dataset=dataset, deleted=False).count() == 1


def test_new_dataset_preview_from_one_session_has_plain_text_input():
    request = MagicMock()
    session = {
        "session_id": "s-1",
        "turns": [{"input": {"input": "Reset my password"}, "output": "Done"}],
        "metrics": {"turns": 1},
    }
    data = {
        "source": {"kind": "sessions", "project_id": PROJECT, "session_ids": ["s-1"]},
        "target": {"new": {"name": "From prod", "kind": "rows"}},
        "expected": "empty",
        "estimate_only": False,
    }
    created = MagicMock(id="job-1")
    with (
        patch.object(dataset_imports, "request_workspace", return_value=MagicMock()),
        patch.object(dataset_imports, "_check_new_name"),
        patch.object(dataset_imports, "authorize_source", return_value=MagicMock()),
        patch.object(dataset_imports, "session_rows", return_value=[session]),
        patch.object(
            dataset_imports.DatasetImportJob.objects, "create", return_value=created
        ) as create,
    ):
        result = dataset_imports.prepare_new_target_preview(request, data)
    assert [c["name"] for c in result["columns"]] == [
        "input",
        "output",
        "session_id",
        "metrics",
    ]
    [item] = result["items"]
    assert item["cells"]["input"] == "Reset my password"
    assert item["cells"]["session_id"] == "s-1"
    assert item["session_id"] == "s-1"
    assert result["summary"]["add"] == 1
    assert create.call_args.kwargs["snapshot"][0] == ["input", "text"]
