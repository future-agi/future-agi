"""Regression tests for per-span unreadable content on public dataset items imports."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from accounts.models import Organization
from model_hub.models.ai_model import AIModel
from model_hub.models.develop_dataset import Column, Dataset, Row
from tracer.models.dataset_import import DatasetImportReceipt
from tracer.models.project import Project
from tracer.services.dataset_bulk import import_spans_bulk_added_ids
from tracer.services.public_dataset_items import add_dataset_items
from tracer.tasks.dataset import (
    SpansUnavailableForExport as TrajectoryContentUnavailable,
)
from tracer.tasks.dataset import write_spans_to_dataset

CONTENT_MISSING = "missing"
CONTENT_STATE_KEY = "content_state"


class _FakeSpanReader:
    def __init__(self, project_id: str, rows_by_id: dict[str, dict]) -> None:
        self._project_id = str(project_id)
        self._rows_by_id = rows_by_id

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def roots_by_trace_ids(
        self,
        trace_ids: list[str],
        *,
        project_id=None,
        org_id=None,
    ) -> list[SimpleNamespace]:
        wanted = {str(tid) for tid in trace_ids}
        return [
            SimpleNamespace(
                id=str(row["id"]),
                trace_id=str(row["trace_id"]),
                project_id=self._project_id,
            )
            for row in self._rows_by_id.values()
            if str(row["trace_id"]) in wanted
        ]

    def list_by_ids(
        self,
        span_ids: list[str],
        *,
        include_heavy: bool = True,
        project_id=None,
        org_id=None,
    ) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(
                id=str(self._rows_by_id[str(sid)]["id"]),
                trace_id=str(self._rows_by_id[str(sid)]["trace_id"]),
                project_id=self._project_id,
            )
            for sid in span_ids
            if str(sid) in self._rows_by_id
        ]

    def export_fields_by_ids(
        self,
        span_ids: list[str],
        field_names: set[str],
        *,
        project_id=None,
        org_id=None,
    ) -> dict[str, dict]:
        return {
            str(sid): dict(self._rows_by_id[str(sid)])
            for sid in span_ids
            if str(sid) in self._rows_by_id
        }


def _make_project_and_dataset():
    org = Organization.objects.create(name=f"Org-{uuid.uuid4().hex[:8]}")
    project = Project.no_workspace_objects.create(
        name=f"Proj-{uuid.uuid4().hex[:8]}",
        organization=org,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    dataset = Dataset.no_workspace_objects.create(
        name=f"DS-{uuid.uuid4().hex[:8]}",
        organization=org,
    )
    input_col = Column.no_workspace_objects.create(
        dataset=dataset,
        name="input",
        data_type="text",
        source="OTHERS",
    )
    return org, project, dataset, input_col


@pytest.mark.django_db
def test_mixed_chunk_writes_good_trace_and_reports_unreadable_trace_failed():
    _org, project, dataset, _input_col = _make_project_and_dataset()
    trace_good = str(uuid.uuid4())
    trace_bad = str(uuid.uuid4())
    span_good = f"span_{uuid.uuid4().hex[:12]}"
    span_bad = f"span_{uuid.uuid4().hex[:12]}"

    reader = _FakeSpanReader(
        str(project.id),
        {
            span_good: {
                "id": span_good,
                "trace_id": trace_good,
                "trace_session_id": None,
                "input": "readable input",
            },
            span_bad: {
                "id": span_bad,
                "trace_id": trace_bad,
                "trace_session_id": None,
                "input": "preview only",
                CONTENT_STATE_KEY: {"input": CONTENT_MISSING},
            },
        },
    )

    with (
        patch("tracer.services.trajectdb.span_reader.get_reader", return_value=reader),
        patch("tracer.services.dataset_bulk.get_reader", return_value=reader),
    ):
        outcome = add_dataset_items(
            project=project,
            dataset=dataset,
            workspace=None,
            kind="trace",
            ids=[trace_good, trace_bad],
        )

    assert outcome == {
        "added": [trace_good],
        "unchanged": [],
        "not_found": [],
        "failed": [trace_bad],
    }
    assert Row.no_workspace_objects.filter(dataset=dataset, deleted=False).count() == 1
    receipts = list(
        DatasetImportReceipt.objects.filter(
            dataset=dataset, project_id=project.id
        ).values_list("span_id", flat=True)
    )
    assert receipts == [span_good]

    # Retrying both ids leaves the good trace unchanged and still reports the bad one.
    with (
        patch("tracer.services.trajectdb.span_reader.get_reader", return_value=reader),
        patch("tracer.services.dataset_bulk.get_reader", return_value=reader),
    ):
        retry_outcome = add_dataset_items(
            project=project,
            dataset=dataset,
            workspace=None,
            kind="trace",
            ids=[trace_good, trace_bad],
        )

    assert retry_outcome == {
        "added": [],
        "unchanged": [trace_good],
        "not_found": [],
        "failed": [trace_bad],
    }
    assert Row.no_workspace_objects.filter(dataset=dataset, deleted=False).count() == 1


@pytest.mark.django_db
def test_all_unreadable_chunk_reports_all_failed_without_raising():
    _org, project, dataset, _input_col = _make_project_and_dataset()
    trace_1 = str(uuid.uuid4())
    trace_2 = str(uuid.uuid4())
    span_1 = f"span_{uuid.uuid4().hex[:12]}"
    span_2 = f"span_{uuid.uuid4().hex[:12]}"

    reader = _FakeSpanReader(
        str(project.id),
        {
            span_1: {
                "id": span_1,
                "trace_id": trace_1,
                "trace_session_id": None,
                "input": "preview 1",
                CONTENT_STATE_KEY: {"input": CONTENT_MISSING},
            },
            span_2: {
                "id": span_2,
                "trace_id": trace_2,
                "trace_session_id": None,
                "input": "preview 2",
                CONTENT_STATE_KEY: {"input": CONTENT_MISSING},
            },
        },
    )

    with (
        patch("tracer.services.trajectdb.span_reader.get_reader", return_value=reader),
        patch("tracer.services.dataset_bulk.get_reader", return_value=reader),
    ):
        outcome = add_dataset_items(
            project=project,
            dataset=dataset,
            workspace=None,
            kind="trace",
            ids=[trace_1, trace_2],
        )

    assert outcome == {
        "added": [],
        "unchanged": [],
        "not_found": [],
        "failed": [trace_1, trace_2],
    }
    assert Row.no_workspace_objects.filter(dataset=dataset, deleted=False).count() == 0
    assert (
        DatasetImportReceipt.objects.filter(
            dataset=dataset, project_id=project.id
        ).count()
        == 0
    )


@pytest.mark.django_db
def test_write_spans_to_dataset_default_still_raises_without_rejected():
    org, project, dataset, input_col = _make_project_and_dataset()
    span_good = f"span_{uuid.uuid4().hex[:12]}"
    span_bad = f"span_{uuid.uuid4().hex[:12]}"

    reader = _FakeSpanReader(
        str(project.id),
        {
            span_good: {
                "id": span_good,
                "trace_id": str(uuid.uuid4()),
                "trace_session_id": None,
                "input": "ok",
            },
            span_bad: {
                "id": span_bad,
                "trace_id": str(uuid.uuid4()),
                "trace_session_id": None,
                "input": "preview",
                CONTENT_STATE_KEY: {"input": CONTENT_MISSING},
            },
        },
    )
    mapping = [
        {
            "column_id": str(input_col.id),
            "column_name": "input",
            "span_field": "input",
        }
    ]

    with (
        patch("tracer.services.trajectdb.span_reader.get_reader", return_value=reader),
        pytest.raises(TrajectoryContentUnavailable),
    ):
        write_spans_to_dataset(
            [span_good, span_bad],
            str(dataset.id),
            mapping,
            project_id=str(project.id),
            org_id=str(org.id),
        )

    assert Row.no_workspace_objects.filter(dataset=dataset, deleted=False).count() == 0


@pytest.mark.django_db
def test_import_spans_bulk_added_ids_pairs_only_written_spans_with_receipts():
    org, project, dataset, input_col = _make_project_and_dataset()
    span_good = f"span_{uuid.uuid4().hex[:12]}"
    span_bad = f"span_{uuid.uuid4().hex[:12]}"

    reader = _FakeSpanReader(
        str(project.id),
        {
            span_good: {
                "id": span_good,
                "trace_id": str(uuid.uuid4()),
                "trace_session_id": None,
                "input": "ok",
            },
            span_bad: {
                "id": span_bad,
                "trace_id": str(uuid.uuid4()),
                "trace_session_id": None,
                "input": "preview",
                CONTENT_STATE_KEY: {"input": CONTENT_MISSING},
            },
        },
    )
    mapping = [
        {
            "column_id": str(input_col.id),
            "column_name": "input",
            "span_field": "input",
        }
    ]
    rejected: set[str] = set()

    with (
        patch("tracer.services.trajectdb.span_reader.get_reader", return_value=reader),
        patch("tracer.services.dataset_bulk.get_reader", return_value=reader),
    ):
        added = import_spans_bulk_added_ids(
            dataset_id=dataset.id,
            project_id=project.id,
            organization=org,
            workspace=None,
            span_ids=[span_good, span_bad],
            column_span_mapping=mapping,
            rejected=rejected,
        )

    assert added == [span_good]
    assert rejected == {span_bad}
    assert Row.no_workspace_objects.filter(dataset=dataset, deleted=False).count() == 1
    receipts = list(
        DatasetImportReceipt.objects.filter(
            dataset=dataset, project_id=project.id
        ).values_list("span_id", flat=True)
    )
    assert receipts == [span_good]
