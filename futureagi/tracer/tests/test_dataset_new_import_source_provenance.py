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
