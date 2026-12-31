"""The Observe bulk import skips what another import already added (TH-16381).

A receipt only knows the spans this route wrote. Add rows writes rows without
receipts, so a trace or session import here also asks the rule every import
follows: model_hub.services.dataset_imports.held_sources.
"""

import uuid

import pytest
from rest_framework import status

from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    ModelTypes,
    SourceChoices,
)
from model_hub.models.develop_dataset import Column, Dataset, Row
from tracer.tests.test_dataset import ch_only_span_row, get_result

URL = "/tracer/dataset/add_to_existing_dataset/"


@pytest.fixture
def session_of_three(organization, workspace, user, observe_project, store_spans):
    """A dataset, and one session of three traces in ClickHouse."""
    dataset = Dataset.no_workspace_objects.create(
        id=uuid.uuid4(),
        name=f"One rule {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=ModelTypes.GENERATIVE_LLM.value,
        source=DatasetSourceChoices.OBSERVE.value,
        user=user,
    )
    column = Column.objects.create(
        id=uuid.uuid4(),
        name="input",
        data_type=DataTypeChoices.JSON.value,
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
    )
    dataset.column_order = [str(column.id)]
    dataset.save(update_fields=["column_order"])
    session = str(uuid.uuid4())
    traces = [str(uuid.uuid4()) for _ in range(3)]
    spans = [f"ch_rule_{uuid.uuid4().hex[:12]}" for _ in range(3)]
    rows = []
    for trace_id, span_id in zip(traces, spans, strict=True):
        row = ch_only_span_row(observe_project, trace_id, span_id)
        row["trace_session_id"] = session
        rows.append(row)
    store_spans(rows)
    return dataset, session, traces, spans


def _hold(dataset, **metadata):
    """A row another import wrote: provenance in its metadata, no receipt."""
    return Row.no_workspace_objects.create(
        dataset=dataset,
        order=Row.no_workspace_objects.filter(dataset=dataset).count(),
        metadata={**metadata, "metadata": {}},
    )


def _add(auth_client, dataset, project, spans, kind):
    response = auth_client.post(
        URL,
        {
            "dataset_id": str(dataset.id),
            "project": str(project.id),
            "bulk_sync": True,
            "source_kind": kind,
            "span_ids": spans,
            "mapping_config": [{"col_name": "input", "span_field": "input"}],
        },
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.json()
    return get_result(response)


def _live(dataset):
    return Row.no_workspace_objects.filter(dataset=dataset, deleted=False).count()


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db(transaction=True)
class TestObserveBulkImportFollowsTheOneRule:
    def test_traces_of_a_session_row_add_rows_wrote_are_skipped(
        self, auth_client, observe_project, session_of_three
    ):
        dataset, session, traces, spans = session_of_three
        # Add rows from sessions: one row for the session, naming two traces.
        _hold(dataset, source_session_id=session, source_trace_ids=traces[:2])

        result = _add(auth_client, dataset, observe_project, spans, "trace")

        # Only the trace the session row does not hold is new.
        assert (result["added"], result["skipped"]) == (1, 2)
        assert _live(dataset) == 2
        added = Row.no_workspace_objects.filter(dataset=dataset).latest("order")
        assert added.metadata["source_trace_id"] == traces[2]

        # The receipts this route wrote still skip it the second time.
        again = _add(auth_client, dataset, observe_project, spans, "trace")
        assert (again["added"], again["skipped"]) == (0, 3)
        assert _live(dataset) == 2

    def test_a_session_row_holds_the_traces_it_lists_under_any_session_id(
        self, auth_client, observe_project, session_of_three
    ):
        dataset, _, traces, spans = session_of_three
        # A merged session: the row recorded another of its ids than the one
        # these spans carry.
        _hold(
            dataset,
            source_session_id=str(uuid.uuid4()),
            source_trace_ids=traces[:2],
        )

        result = _add(auth_client, dataset, observe_project, spans, "trace")

        assert (result["added"], result["skipped"]) == (1, 2)
        assert _live(dataset) == 2

    def test_a_trace_row_add_rows_wrote_is_skipped(
        self, auth_client, observe_project, session_of_three
    ):
        dataset, session, traces, spans = session_of_three
        _hold(dataset, source_trace_id=traces[0], source_session_id=session)

        result = _add(auth_client, dataset, observe_project, spans, "trace")

        assert (result["added"], result["skipped"]) == (2, 1)
        assert _live(dataset) == 3

    def test_a_session_row_from_before_trace_ids_were_recorded_holds_every_trace(
        self, auth_client, observe_project, session_of_three
    ):
        dataset, session, _, spans = session_of_three
        _hold(dataset, source_session_id=session)

        for kind in ("trace", "session"):
            result = _add(auth_client, dataset, observe_project, spans, kind)
            assert (result["added"], result["skipped"]) == (0, 3)
        assert _live(dataset) == 1

    def test_a_span_import_keeps_to_its_own_receipts(
        self, auth_client, observe_project, session_of_three
    ):
        dataset, session, traces, spans = session_of_three
        _hold(dataset, source_session_id=session, source_trace_ids=traces)

        # Spans are not traces: two spans of one trace are different rows.
        result = _add(auth_client, dataset, observe_project, spans, "span")

        assert (result["added"], result["skipped"]) == (3, 0)
        assert _live(dataset) == 4

    def test_a_span_row_does_not_hold_its_trace_or_session(
        self, auth_client, observe_project, session_of_three
    ):
        from model_hub.services.dataset_imports import held_sources

        dataset, session, traces, spans = session_of_three
        _add(auth_client, dataset, observe_project, spans[:1], "span")

        held = held_sources(dataset, session_ids=[session], trace_ids=traces)
        assert not held.holds_trace(traces[0], session)
        assert not held.holds_session([session])

        result = _add(auth_client, dataset, observe_project, spans, "trace")
        # The span's receipt skips that one span; the other two traces are new.
        assert (result["added"], result["skipped"]) == (2, 1)
