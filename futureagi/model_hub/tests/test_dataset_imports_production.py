"""Production session and trace imports: new dataset targets, provenance metadata,
and deduplication by source session / trace ID."""

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    ModelTypes,
    SourceChoices,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.serializers.dataset_imports import (
    DatasetImportJobResponseSerializer,
    DatasetImportPreviewResponseSerializer,
    ImportRequestSerializer,
)
from model_hub.services import dataset_imports
from model_hub.services.dataset_imports import (
    execute_import_job,
    map_rows,
    skip_duplicates,
    source_items,
    source_metadata,
    write_rows,
)
from model_hub.tests.test_dataset_imports import URL
from model_hub.tests.test_dataset_imports import actors as actors
from model_hub.tests.test_dataset_imports_sessions import project_of

PROJECT = "11111111-1111-1111-1111-111111111111"


def _col(name, data_type="text"):
    return SimpleNamespace(name=name, data_type=data_type)


def _sessions(**extra):
    return {"source": {"kind": "sessions"}, "expected": "empty", **extra}


def _declared_valid(serializer_class, result):
    serializer = serializer_class(data={"status": True, "result": result})
    return serializer.is_valid(), serializer.errors


# ---- Serializer: new target and dedupe validation ----------------------------


@pytest.mark.parametrize("kind", ["sessions", "traces"])
def test_serializer_accepts_new_target_for_production_sources(kind):
    dedupe = {"sessions": "source_session_id", "traces": "source_trace_id"}[kind]
    serializer = ImportRequestSerializer(
        data={
            "source": {"kind": kind, "project_id": PROJECT},
            "target": {"new": {"name": "From prod", "kind": "rows"}},
            "dedupe": dedupe,
        }
    )
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["target"] == {
        "new": {"name": "From prod", "kind": "rows"}
    }
    assert serializer.validated_data["dedupe"] == dedupe


@pytest.mark.parametrize("kind", ["sessions", "traces"])
def test_serializer_accepts_new_target_without_kind_and_with_dedupe_none(kind):
    serializer = ImportRequestSerializer(
        data={
            "source": {"kind": kind, "project_id": PROJECT},
            "target": {"new": {"name": "Prod snapshot"}},
            "dedupe": "none",
        }
    )
    assert serializer.is_valid(), serializer.errors


def test_serializer_rejects_mismatched_dedupe_and_unsupported_new_targets():
    wrong_session_dedupe = ImportRequestSerializer(
        data={
            "source": {"kind": "sessions", "project_id": PROJECT},
            "target": {"dataset_id": PROJECT},
            "dedupe": "source_trace_id",
        }
    )
    assert not wrong_session_dedupe.is_valid()
    assert "dedupe" in wrong_session_dedupe.errors

    wrong_trace_dedupe = ImportRequestSerializer(
        data={
            "source": {"kind": "traces", "project_id": PROJECT},
            "target": {"dataset_id": PROJECT},
            "dedupe": "source_session_id",
        }
    )
    assert not wrong_trace_dedupe.is_valid()
    assert "dedupe" in wrong_trace_dedupe.errors

    dataset_with_session_dedupe = ImportRequestSerializer(
        data={
            "source": {"kind": "dataset", "dataset_id": PROJECT},
            "target": {"dataset_id": PROJECT},
            "dedupe": "source_session_id",
        }
    )
    assert not dataset_with_session_dedupe.is_valid()
    assert "dedupe" in dataset_with_session_dedupe.errors

    match_with_dedupe = ImportRequestSerializer(
        data={
            "source": {"kind": "traces", "project_id": PROJECT},
            "target": {"dataset_id": PROJECT},
            "shape": "match_rows",
            "match": {"by": "metadata", "key": "row_id"},
            "dedupe": "source_trace_id",
        }
    )
    assert not match_with_dedupe.is_valid()
    assert "dedupe" in match_with_dedupe.errors

    generate_new = ImportRequestSerializer(
        data={
            "source": {"kind": "generate", "basis": "description", "n": 1},
            "target": {"new": {"name": "x", "kind": "rows"}},
        }
    )
    assert not generate_new.is_valid()

    match_new = ImportRequestSerializer(
        data={
            "source": {"kind": "traces", "project_id": PROJECT},
            "target": {"new": {"name": "x"}},
            "shape": "match_rows",
            "match": {"by": "metadata", "key": "row_id"},
        }
    )
    assert not match_new.is_valid()


# ---- Preview items, provenance metadata, and skip_duplicates -----------------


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


def test_session_items_carry_the_ids_the_session_is_stored_under():
    raw = [{"session_id": "sent-1", "source_session_ids": ["own-1", "older-1"]}]
    [item] = source_items(raw, [{}], "sessions")
    assert item["session_id"] == "sent-1"
    assert item["source_session_ids"] == ["own-1", "older-1"]
    # The row records the session's own id, not the id the trace sent.
    assert source_metadata(item) == {"source_session_id": "own-1", "metadata": {}}
    # A trace row names its session by that id already.
    assert "source_session_ids" not in source_items(raw, [{}], "traces")[0]


def test_skip_duplicates_matches_a_session_under_any_of_its_ids():
    items = [
        {"temp_id": "0", "session_id": "sent-1", "source_session_ids": ["own-1"]},
        # The same session again, read without the id the trace sent.
        {"temp_id": "1", "session_id": "own-1", "source_session_ids": ["own-1"]},
        {"temp_id": "2", "session_id": "sent-2", "source_session_ids": ["own-2"]},
    ]
    kept, skipped = skip_duplicates(None, items, "source_session_id")
    assert [i["temp_id"] for i in kept] == ["0", "2"]
    assert skipped == [{"temp_id": "1", "session_id": "own-1"}]
    assert skip_duplicates(None, items, "none") == (items, [])
    # A trace is matched by its trace id alone, whatever session it is in.
    traces = [
        {"temp_id": "0", "trace_id": "t-1", "session_id": "own-1"},
        {"temp_id": "1", "trace_id": "t-2", "session_id": "own-1"},
    ]
    assert skip_duplicates(None, traces, "source_trace_id") == (traces, [])


def test_skip_duplicates_without_dataset_drops_only_batch_repeats():
    items = [
        {"temp_id": "0", "session_id": "s-1"},
        {"temp_id": "1", "session_id": "s-1"},
        {"temp_id": "2", "session_id": "s-2"},
    ]
    kept, skipped = skip_duplicates(None, items, "source_session_id")
    assert [i["temp_id"] for i in kept] == ["0", "2"]
    assert skipped == [{"temp_id": "1", "session_id": "s-1"}]
    assert skip_duplicates(None, items, "none") == (items, [])


def test_trace_rows_attaches_trace_id_and_session_id():
    project = SimpleNamespace(id=uuid.uuid4(), pk=1, organization_id=uuid.uuid4())
    reader = MagicMock()
    reader.export_fields_by_ids.return_value = {
        "span-1": {
            "id": "span-1",
            "input": {"input": "Hello"},
            "output": "Hi",
            "trace_id": "trace-101",
            "trace_session_id": "sess-202",
        }
    }
    ctx = MagicMock()
    ctx.__enter__.return_value = reader
    ctx.__exit__.return_value = False
    with (
        patch(
            "tracer.views.dataset._root_span_ids_for_trace_ids",
            return_value=["span-1"],
        ),
        patch("tracer.services.trajectdb.span_reader.get_reader", return_value=ctx),
        patch(
            "tracer.utils.media_offload.resolve_media",
            side_effect=lambda span, _pk: span,
        ),
    ):
        rows = dataset_imports.trace_rows(
            MagicMock(), project, {"kind": "traces", "trace_ids": ["trace-101"]}
        )
    assert rows == [
        {
            "input": {"input": "Hello"},
            "output": "Hi",
            "trace_id": "trace-101",
            "session_id": "sess-202",
        }
    ]
    requested_fields = reader.export_fields_by_ids.call_args.args[1]
    assert {"input", "output", "trace_id", "trace_session_id"} <= requested_fields


def test_new_dataset_preview_from_session_unwraps_text_and_sets_columns():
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
        "dedupe": "source_session_id",
    }
    created = MagicMock(id=uuid.uuid4())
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
        "conversation",
        "metrics",
    ]
    [item] = result["items"]
    assert item["cells"]["input"] == "Reset my password"
    # Every turn is kept, not only the first question and the last answer.
    assert item["cells"]["conversation"] == {"turns": session["turns"]}
    assert item["cells"]["session_id"] == "s-1"
    assert item["session_id"] == "s-1"
    assert result["summary"]["add"] == 1
    assert result["summary"]["skip_duplicates"] == 0
    assert create.call_args.kwargs["snapshot"][0] == ["input", "text"]


# ---- Real-DB end-to-end API tests: dedupe and new target ---------------------


def _dataset(organization, workspace, user):
    return Dataset.objects.create(
        name=f"Prod sessions {uuid.uuid4()}",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
        model_type=ModelTypes.GENERATIVE_LLM.value,
        column_order=[],
        column_config={},
    )


@pytest.mark.django_db
def test_reimporting_same_session_skips_duplicate_and_soft_delete_allows_reimport(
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
    assert row.metadata is not None
    assert row.metadata["source_session_id"] == "s-1"
    assert row.cell_set.get().value == "Hi"

    again, skipped = skip_duplicates(dataset, items, "source_session_id")
    assert again == [] and skipped == [{"temp_id": "0", "session_id": "s-1"}]
    assert Row.objects.filter(dataset=dataset, deleted=False).count() == 1

    # Soft-deleted rows do not block re-importing the same session.
    row.deleted = True
    row.save(update_fields=["deleted"])
    reimported, skipped = skip_duplicates(dataset, items, "source_session_id")
    assert len(reimported) == 1 and skipped == []


@pytest.mark.django_db
def test_api_session_dedupe_preview_and_commit_recheck(actors, monkeypatch):
    a, _, client, _, _ = actors
    project = project_of(a)
    monkeypatch.setattr(
        dataset_imports,
        "_session_export",
        lambda _project, ids: [
            {
                "session_id": sid,
                "user_id": None,
                "metrics": {},
                "turns": [{"input": {"input": f"Prompt {sid}"}, "output": "OK"}],
            }
            for sid in ids
        ],
    )
    source: dict[str, Any] = {
        "kind": "sessions",
        "project_id": str(project.id),
        "session_ids": ["s-1", "s-2"],
    }
    body: dict[str, Any] = {
        "op": "preview",
        "source": source,
        "target": {"dataset_id": str(a["dataset"].id)},
        "shape": "row",
        "mapping": [],
        "expected": "empty",
        "dedupe": "source_session_id",
    }

    # First preview + commit writes both sessions with provenance metadata.
    first_preview = client.post(URL, body, format="json")
    assert first_preview.status_code == 200, first_preview.content
    first_result = first_preview.json()["result"]
    assert _declared_valid(DatasetImportPreviewResponseSerializer, first_result) == (
        True,
        {},
    )
    assert first_result["summary"]["add"] == 2
    assert first_result["summary"]["skip_duplicates"] == 0
    assert [i["session_id"] for i in first_result["items"]] == ["s-1", "s-2"]

    # Also take a second concurrent preview BEFORE committing the first!
    concurrent_preview = client.post(URL, body, format="json").json()["result"]
    assert concurrent_preview["summary"]["add"] == 2

    commit_resp = client.post(
        URL,
        {
            **body,
            "op": "commit",
            "preview_id": first_result["preview_id"],
            "idempotency_key": str(uuid.uuid4()),
            "temp_ids": ["0", "1"],
        },
        format="json",
    )
    assert commit_resp.status_code == 202, commit_resp.content
    job_id = commit_resp.json()["result"]["job_id"]
    execute_import_job(job_id)
    assert (
        Row.no_workspace_objects.filter(dataset=a["dataset"], deleted=False).count()
        == 2
    )

    # Next preview with s-1 (existing) + s-3 (new) skips s-1 and keeps s-3.
    reimport_body = {
        **body,
        "source": {**source, "session_ids": ["s-1", "s-3"]},
    }
    second_preview = client.post(URL, reimport_body, format="json")
    assert second_preview.status_code == 200, second_preview.content
    second_result = second_preview.json()["result"]
    assert _declared_valid(DatasetImportPreviewResponseSerializer, second_result) == (
        True,
        {},
    )
    assert second_result["summary"]["add"] == 1
    assert second_result["summary"]["skip_duplicates"] == 1
    assert [i["session_id"] for i in second_result["items"]] == ["s-3"]
    assert second_result["skipped"] == [{"temp_id": "0", "session_id": "s-1"}]

    # With dedupe="none", s-1 is NOT skipped.
    none_preview = client.post(URL, {**reimport_body, "dedupe": "none"}, format="json")
    assert none_preview.status_code == 200, none_preview.content
    none_result = none_preview.json()["result"]
    assert none_result["summary"]["add"] == 2
    assert none_result["summary"]["skip_duplicates"] == 0
    assert "skipped" not in none_result

    # Committing the stale concurrent preview re-checks dedupe at execute time.
    stale_commit = client.post(
        URL,
        {
            **body,
            "op": "commit",
            "preview_id": concurrent_preview["preview_id"],
            "idempotency_key": str(uuid.uuid4()),
            "temp_ids": ["0", "1"],
        },
        format="json",
    )
    assert stale_commit.status_code == 202, stale_commit.content
    stale_job_id = stale_commit.json()["result"]["job_id"]
    execute_import_job(stale_job_id)
    stale_job = client.get(f"{URL}jobs/{stale_job_id}/").json()["result"]
    assert _declared_valid(DatasetImportJobResponseSerializer, stale_job) == (True, {})
    assert stale_job["result"] == {
        "dataset_id": str(a["dataset"].id),
        "rows_created": 0,
        "added": 0,
        "skipped_duplicates": 2,
    }
    assert (
        Row.no_workspace_objects.filter(dataset=a["dataset"], deleted=False).count()
        == 2
    )


@pytest.mark.django_db
def test_api_trace_new_target_preview_commit_and_subsequent_dedupe(actors, monkeypatch):
    a, b, client, _, _ = actors
    project = project_of(a)
    foreign_project = project_of(b)
    trace_id = str(uuid.uuid4())
    monkeypatch.setattr(
        dataset_imports,
        "trace_rows",
        lambda _req, _proj, _src: [
            {
                "input": {"input": "Trace prompt 1"},
                "output": "Trace answer 1",
                "trace_id": trace_id,
                "session_id": "sess-1",
            },
            {
                "input": {"input": "Trace prompt 1 dup"},
                "output": "Trace answer 1 dup",
                "trace_id": trace_id,
                "session_id": "sess-1",
            },
        ],
    )
    new_name = f"Traces New {uuid.uuid4()}"
    trace_source: dict[str, Any] = {
        "kind": "traces",
        "project_id": str(project.id),
        "trace_ids": [trace_id],
    }
    body: dict[str, Any] = {
        "op": "preview",
        "source": trace_source,
        "target": {"new": {"name": new_name, "kind": "rows"}},
        "shape": "per_trace",
        "granularity": "per_trace",
        "expected": "empty",
        "dedupe": "source_trace_id",
    }

    # Cross-org project cannot be used to create a new dataset.
    foreign_resp = client.post(
        URL,
        {**body, "source": {**trace_source, "project_id": str(foreign_project.id)}},
        format="json",
    )
    assert foreign_resp.status_code == 404, foreign_resp.content

    preview_resp = client.post(URL, body, format="json")
    assert preview_resp.status_code == 200, preview_resp.content
    preview_result = preview_resp.json()["result"]
    assert _declared_valid(DatasetImportPreviewResponseSerializer, preview_result) == (
        True,
        {},
    )
    assert [c["name"] for c in preview_result["columns"]] == [
        "input",
        "output",
        "trace_id",
        "session_id",
    ]
    assert preview_result["summary"]["add"] == 1
    assert preview_result["summary"]["skip_duplicates"] == 1
    assert preview_result["items"][0]["cells"]["input"] == "Trace prompt 1"
    assert preview_result["items"][0]["trace_id"] == trace_id
    assert preview_result["v1"]["rows"] == 1

    commit_resp = client.post(
        URL,
        {
            **body,
            "op": "commit",
            "preview_id": preview_result["preview_id"],
            "idempotency_key": str(uuid.uuid4()),
            "temp_ids": [preview_result["items"][0]["temp_id"]],
        },
        format="json",
    )
    assert commit_resp.status_code == 202, commit_resp.content
    job = commit_resp.json()["result"]
    assert _declared_valid(DatasetImportJobResponseSerializer, job) == (True, {})
    assert job["state"] == "done"
    created = Dataset.no_workspace_objects.get(name=new_name)
    assert str(created.id) == job["result"]["dataset_id"]
    [row] = list(Row.no_workspace_objects.filter(dataset=created, deleted=False))
    assert row.metadata is not None
    assert row.metadata["source_trace_id"] == trace_id
    assert row.metadata["source_session_id"] == "sess-1"
    values = dict(
        Cell.no_workspace_objects.filter(row=row).values_list("column__name", "value")
    )
    assert values["input"] == "Trace prompt 1"
    assert values["trace_id"] == trace_id

    # Re-importing the same trace into the newly created dataset skips it.
    reimport_resp = client.post(
        URL,
        {
            **body,
            "target": {"dataset_id": str(created.id)},
        },
        format="json",
    )
    assert reimport_resp.status_code == 200, reimport_resp.content
    reimport_result = reimport_resp.json()["result"]
    assert reimport_result["summary"]["add"] == 0
    assert reimport_result["summary"]["skip_duplicates"] == 2


def test_trace_and_session_output_wrappers_unwrap_only_for_output_columns():
    from types import SimpleNamespace

    from model_hub.services.dataset_imports import map_rows, unwrap_text

    def _col(name, data_type="text"):
        return SimpleNamespace(name=name, data_type=data_type)

    trace_data = {"source": {"kind": "traces"}, "expected": "production_output"}
    trace_rows = [
        {
            "input": {"prompt": "Hi"},
            "output": {"answer": "Hello"},
        }
    ]
    [record] = map_rows(
        trace_rows,
        [_col("input"), _col("output"), _col("expected_output")],
        trace_data,
    )
    assert record == {
        "input": "Hi",
        "output": "Hello",
        "expected_output": "Hello",
    }

    session_data = {"source": {"kind": "sessions"}, "expected": "production_output"}
    session_rows = [
        {
            "session_id": "s-1",
            "turns": [
                {"input": {"question": "Where is it?"}, "output": {"response": "Here"}}
            ],
        }
    ]
    [session_record] = map_rows(
        session_rows,
        [_col("input"), _col("response"), _col("expected")],
        session_data,
    )
    assert session_record == {
        "input": "Where is it?",
        "response": "Here",
        "expected": "Here",
    }

    # Output-only keys must not unwrap on input columns; non-string or multi-key
    # objects remain untouched.
    assert unwrap_text({"answer": "x"}, "input") == {"answer": "x"}
    assert unwrap_text({"output": "x"}, "input") == {"output": "x"}
    assert unwrap_text({"output": 3}, "output") == {"output": 3}
    assert unwrap_text({"output": "a", "extra": "b"}, "output") == {
        "output": "a",
        "extra": "b",
    }
    assert unwrap_text({"output": "Hello"}, "output") == "Hello"
    assert unwrap_text({"response": "Hello"}, "expected_response") == "Hello"
    assert unwrap_text({"question": "q"}, "question") == "q"
