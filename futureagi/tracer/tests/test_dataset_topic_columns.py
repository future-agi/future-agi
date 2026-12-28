"""The columns a dataset built from an Insights topic adds to its rows' spans:
what the row's whole trace used, and how Topics read its session."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from model_hub.models.develop_dataset import Cell, Column, Dataset
from tracer.models.topics import FactOutcome
from tracer.services.topics import loop, store
from tracer.tasks.dataset import write_spans_to_dataset
from tracer.tests import _topics

FIELDS = {
    "result": loop.RESULT_FIELD,
    "outcome": loop.OUTCOME_FIELD,
    "what_went_wrong": loop.FAILURE_FIELD,
    "model": "trace_model",
    "cost": "trace_cost",
    "session_id": "session_id",
}


class _Reader:
    """The export reader, with the spans, usage and models it is given."""

    def __init__(self, spans, *, usage=None, models=None, remap=None):
        self.spans = {span["id"]: span for span in spans}
        self.usage = usage or {}
        self.models = models or {}
        self.remap = remap or {}
        self.fields = set()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def export_fields_by_ids(self, span_ids, fields, **_scope):
        self.fields |= set(fields)
        return {span_id: self.spans[span_id] for span_id in span_ids}

    def usage_by_trace_ids(self, trace_ids, *, project_id):
        return {
            trace_id: SimpleNamespace(cost=self.usage[trace_id])
            for trace_id in trace_ids
            if trace_id in self.usage
        }

    def models_by_trace_ids(self, trace_ids, *, project_id):
        return {t: self.models[t] for t in trace_ids if t in self.models}

    def resolve_ids(self, _table, ids):
        return {}, {one: self.remap.get(one, one) for one in ids}


def _span(session=None):
    return {
        "id": f"span-{uuid.uuid4().hex[:8]}",
        "trace_id": str(uuid.uuid4()),
        "trace_session_id": session,
        # What the root says of itself: no model, no price.
        "model": "",
        "cost": 0.0,
    }


def _build(project, topic, reader):
    dataset = Dataset.no_workspace_objects.create(
        name=f"Cases {uuid.uuid4().hex[:6]}",
        organization=project.organization,
        workspace=project.workspace,
        metadata={loop.TOPIC_KEY: loop.topic_reference(topic)} if topic else {},
    )
    columns = {
        name: Column.no_workspace_objects.create(
            dataset=dataset,
            name=name,
            data_type="float" if name == "cost" else "text",
            source="OTHERS",
        )
        for name in FIELDS
    }
    with patch("tracer.services.clickhouse.v2.get_reader", return_value=reader):
        write_spans_to_dataset(
            list(reader.spans),
            dataset.id,
            [
                {
                    "column_id": str(columns[name].id),
                    "column_name": name,
                    "span_field": field,
                }
                for name, field in FIELDS.items()
            ],
            project_id=str(project.id),
            org_id=str(project.organization_id),
        )
    rows: dict = {}
    for cell in Cell.objects.filter(dataset=dataset).select_related("row", "column"):
        rows.setdefault(cell.row.order, {})[cell.column.name] = cell.value
    return [rows[order] for order in sorted(rows)]


def _read(project, unit_id, outcome, said=""):
    store.upsert_fact(
        project,
        "sessions",
        unit_id,
        started_at=timezone.now(),
        outcome=outcome,
        lens_readings={"short": {"answer": said}},
    )


@pytest.mark.django_db
class TestTopicColumns:
    def test_a_row_says_how_its_session_went(self, observe_project):
        _topics.live(observe_project)
        refunds = _topics.topic(observe_project, "Refunds")
        wrong, right, unread = (str(uuid.uuid4()) for _ in range(3))
        _read(observe_project, wrong, FactOutcome.UNRESOLVED, "Gave up too early")
        _read(observe_project, right, FactOutcome.RESOLVED)
        reader = _Reader([_span(wrong), _span(right), _span(unread)])

        rows = _build(observe_project, refunds, reader)

        assert [
            (row["result"], row["outcome"], row["what_went_wrong"]) for row in rows
        ] == [
            ("Went wrong", "Unresolved", "Gave up too early"),
            ("Went right", "Resolved", ""),
            (None, None, None),
        ]
        # Turns of one conversation can be put together again.
        assert [row["session_id"] for row in rows] == [wrong, right, unread]
        # No column of the spans table is named like them.
        assert not reader.fields & {*loop.TOPIC_FIELDS, "trace_cost", "trace_model"}

    def test_a_shortfalls_rows_all_went_wrong(self, observe_project):
        _topics.live(observe_project)
        short = _topics.topic(observe_project, "Said it was done", lens="short")
        session = str(uuid.uuid4())
        _read(observe_project, session, FactOutcome.RESOLVED, "Said it was done")

        [row] = _build(observe_project, short, _Reader([_span(session)]))

        assert (row["result"], row["outcome"]) == ("Went wrong", "Resolved")
        assert row["what_went_wrong"] == "Said it was done"

    def test_a_session_is_read_under_the_id_its_older_id_leads_to(
        self, observe_project
    ):
        _topics.live(observe_project)
        refunds = _topics.topic(observe_project, "Refunds")
        raw, kept = (str(uuid.uuid4()) for _ in range(2))
        _read(observe_project, kept, FactOutcome.ESCALATED)

        [row] = _build(
            observe_project, refunds, _Reader([_span(raw)], remap={raw: kept})
        )

        assert row["outcome"] == "Escalated"

    def test_a_project_that_counts_traces_reads_the_trace(self, observe_project):
        _topics.live(observe_project, unit="traces")
        loops = _topics.topic(observe_project, "Looped on lint errors")
        span = _span()
        store.upsert_fact(
            observe_project,
            "traces",
            span["trace_id"],
            started_at=timezone.now(),
            outcome=FactOutcome.ABANDONED,
        )

        [row] = _build(observe_project, loops, _Reader([span]))

        assert (row["result"], row["outcome"]) == ("Went wrong", "Abandoned")


@pytest.mark.django_db
class TestWholeTrace:
    def test_a_row_has_the_model_and_price_of_its_whole_trace(self, observe_project):
        priced, unpriced = _span(), _span()
        reader = _Reader(
            [priced, unpriced],
            usage={priced["trace_id"]: 0.0084, unpriced["trace_id"]: None},
            models={priced["trace_id"]: "gpt-3.5-turbo"},
        )

        rows = _build(observe_project, None, reader)

        assert [(row["model"], row["cost"]) for row in rows] == [
            ("gpt-3.5-turbo", "0.0084"),
            # A price nobody knows is left out, never written as zero.
            (None, None),
        ]
