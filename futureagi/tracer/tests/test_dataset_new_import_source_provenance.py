"""Regression tests for source provenance persistence on new-dataset span imports."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest

from accounts.models import Organization
from model_hub.models.develop_dataset import Column, Dataset, Row
from tracer.tasks.dataset import write_spans_to_dataset


class _FakeExportReader:
    def __init__(self, rows_by_id: dict[str, dict]) -> None:
        self._rows_by_id = rows_by_id
        self.requested_fields: list[set[str]] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def export_fields_by_ids(
        self,
        span_ids: list[str],
        field_names: set[str],
        *,
        project_id=None,
        org_id=None,
    ) -> dict[str, dict]:
        self.requested_fields.append(set(field_names))
        return {
            str(sid): dict(self._rows_by_id[str(sid)])
            for sid in span_ids
            if str(sid) in self._rows_by_id
        }


def _dedupe_candidates(dataset: Dataset, items: list[dict], dedupe_key: str):
    """Mirror production dataset import dedup lookup against persisted Row.metadata."""
    field = {"source_session_id": "session_id", "source_trace_id": "trace_id"}[
        dedupe_key
    ]
    wanted = {item[field] for item in items if item.get(field)}
    existing = set()
    if wanted:
        existing = {
            str(value)
            for value in Row.no_workspace_objects.filter(
                dataset=dataset,
                deleted=False,
                **{f"metadata__{dedupe_key}__in": sorted(wanted)},
            ).values_list(f"metadata__{dedupe_key}", flat=True)
        }
    kept, skipped = [], []
    for item in items:
        value = item.get(field)
        if value and value in existing:
            skipped.append(item)
        else:
            kept.append(item)
    return kept, skipped


@pytest.mark.django_db
def test_write_spans_to_dataset_persists_source_session_and_trace_ids_for_dedup():
    org = Organization.objects.create(
        name=f"Org-{uuid.uuid4().hex[:8]}",
    )
    dataset = Dataset.no_workspace_objects.create(
        name=f"NewTraceImport-{uuid.uuid4().hex[:8]}",
        organization=org,
    )
    input_col = Column.no_workspace_objects.create(
        dataset=dataset,
        name="input",
        data_type="text",
        source="OTHERS",
    )

    span_1 = f"span_{uuid.uuid4().hex[:12]}"
    span_2 = f"span_{uuid.uuid4().hex[:12]}"
    trace_1 = str(uuid.uuid4())
    trace_2 = str(uuid.uuid4())
    session_1 = str(uuid.uuid4())
    project_id = str(uuid.uuid4())

    reader = _FakeExportReader(
        {
            span_1: {
                "id": span_1,
                "input": "hello",
                "trace_id": trace_1,
                "trace_session_id": session_1,
            },
            span_2: {
                "id": span_2,
                "input": "world",
                "trace_id": trace_2,
                "trace_session_id": None,
            },
        }
    )

    with patch("tracer.services.clickhouse.v2.get_reader", return_value=reader):
        result = write_spans_to_dataset(
            [span_1, span_2],
            dataset.id,
            [
                {
                    "column_id": str(input_col.id),
                    "column_name": "input",
                    "span_field": "input",
                }
            ],
            project_id=project_id,
            org_id=str(org.id),
            source_context={"kind": "trace", "project_id": project_id},
        )

    assert result["rows_created"] == 2
    assert reader.requested_fields
    assert {"trace_id", "trace_session_id"}.issubset(reader.requested_fields[0])

    rows = list(
        Row.no_workspace_objects.filter(dataset=dataset, deleted=False).order_by(
            "order"
        )
    )
    assert len(rows) == 2
    assert rows[0].metadata["source_context"] == {
        "kind": "trace",
        "project_id": project_id,
    }
    assert rows[0].metadata["source_trace_id"] == trace_1
    assert rows[0].metadata["source_session_id"] == session_1

    assert rows[1].metadata["source_trace_id"] == trace_2
    assert "source_session_id" not in rows[1].metadata

    # Re-importing the same session or trace into this dataset deduplicates (skip > 0)
    # and keeps the row count unchanged.
    kept_sessions, skipped_sessions = _dedupe_candidates(
        dataset,
        [{"session_id": session_1}, {"session_id": str(uuid.uuid4())}],
        "source_session_id",
    )
    assert len(skipped_sessions) == 1
    assert skipped_sessions[0]["session_id"] == session_1
    assert len(kept_sessions) == 1

    kept_traces, skipped_traces = _dedupe_candidates(
        dataset,
        [{"trace_id": trace_1}, {"trace_id": trace_2}],
        "source_trace_id",
    )
    assert len(skipped_traces) == 2
    assert len(kept_traces) == 0
    assert Row.no_workspace_objects.filter(dataset=dataset, deleted=False).count() == 2


@pytest.mark.django_db
def test_write_spans_to_dataset_supports_session_id_key_and_no_source_context():
    org = Organization.objects.create(
        name=f"Org-{uuid.uuid4().hex[:8]}",
    )
    dataset = Dataset.no_workspace_objects.create(
        name=f"SessionFallback-{uuid.uuid4().hex[:8]}",
        organization=org,
    )
    input_col = Column.no_workspace_objects.create(
        dataset=dataset,
        name="input",
        data_type="text",
        source="OTHERS",
    )

    span_id = f"span_{uuid.uuid4().hex[:12]}"
    trace_id = str(uuid.uuid4())
    session_id = str(uuid.uuid4())

    reader = _FakeExportReader(
        {
            span_id: {
                "id": span_id,
                "input": "hello",
                "trace_id": trace_id,
                "session_id": session_id,
            }
        }
    )

    with patch("tracer.services.clickhouse.v2.get_reader", return_value=reader):
        result = write_spans_to_dataset(
            [span_id],
            dataset.id,
            [
                {
                    "column_id": str(input_col.id),
                    "column_name": "input",
                    "span_field": "input",
                }
            ],
            project_id=str(uuid.uuid4()),
            org_id=str(org.id),
            source_context=None,
        )

    assert result["rows_created"] == 1
    row = Row.no_workspace_objects.get(dataset=dataset, deleted=False)
    assert row.metadata == {
        "source_trace_id": trace_id,
        "source_session_id": session_id,
    }


@pytest.mark.django_db
def test_add_rows_skips_what_a_new_dataset_from_observe_already_holds():
    """Both imports follow one rule: the rows this import writes are found by
    the Add rows deduplication, for a session and for a trace."""
    from model_hub.services.dataset_imports import skip_duplicates, source_items

    org = Organization.objects.create(name=f"Org-{uuid.uuid4().hex[:8]}")
    dataset = Dataset.no_workspace_objects.create(
        name=f"OneRule-{uuid.uuid4().hex[:8]}",
        organization=org,
    )
    input_col = Column.no_workspace_objects.create(
        dataset=dataset,
        name="input",
        data_type="text",
        source="OTHERS",
    )
    project_id = str(uuid.uuid4())
    session = str(uuid.uuid4())
    other_session = str(uuid.uuid4())
    traces = [str(uuid.uuid4()), str(uuid.uuid4())]
    spans = [f"span_{uuid.uuid4().hex[:12]}" for _ in traces]
    # One session of two traces: this import writes one row per trace.
    reader = _FakeExportReader(
        {
            span: {
                "id": span,
                "input": "hello",
                "trace_id": trace,
                "trace_session_id": session,
            }
            for span, trace in zip(spans, traces, strict=True)
        }
    )
    with patch("tracer.services.clickhouse.v2.get_reader", return_value=reader):
        write_spans_to_dataset(
            spans,
            dataset.id,
            [
                {
                    "column_id": str(input_col.id),
                    "column_name": "input",
                    "span_field": "input",
                }
            ],
            project_id=project_id,
            org_id=str(org.id),
            source_context={"kind": "session", "project_id": project_id},
        )
    assert Row.no_workspace_objects.filter(dataset=dataset, deleted=False).count() == 2

    # Add rows names a session by the id its traces sent, and carries its own id.
    session_items = source_items(
        [
            {"session_id": "sent-by-the-app", "source_session_ids": [session]},
            {"session_id": "another-one", "source_session_ids": [other_session]},
        ],
        [{}, {}],
        "sessions",
    )
    kept, skipped = skip_duplicates(dataset, session_items, "source_session_id")
    assert skipped == [{"temp_id": "0", "session_id": "sent-by-the-app"}]
    assert [item["session_id"] for item in kept] == ["another-one"]
    assert skip_duplicates(dataset, session_items, "none") == (session_items, [])

    new_trace = str(uuid.uuid4())
    trace_items = source_items(
        [
            {"trace_id": traces[0], "session_id": session},
            {"trace_id": new_trace, "session_id": session},
        ],
        [{}, {}],
        "traces",
    )
    kept, skipped = skip_duplicates(dataset, trace_items, "source_trace_id")
    assert skipped == [{"temp_id": "0", "trace_id": traces[0]}]
    # A trace is matched by its own id: another trace of a held session is new.
    assert [item["trace_id"] for item in kept] == [new_trace]
