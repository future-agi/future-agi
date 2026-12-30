"""Annotation queues serve a span or trace as the trace and span details do.

A queue item that names a span, or a trace, of a simulated call is served
(queue export, annotate-detail and its preview, the content reads behind them)
without the call's recordings, and with no URL at all, where the call's run
keeps none; where the run keeps them it is served with them. The trace is
decided by every row of it (the evidence read), a mark or run reference held
only in resource attributes included, and the resource attributes the content
serves are served as the rest of the span is. A read that reaches no verdict
serves nothing: the single-item read and the export are unavailable, and the
dataset export reads the item withheld. The text served beside an item (its
evals, the notes and text values of its scores, its item notes and review
notes) is served as its content is, on both exports.

The trace store is stood in for (its reader and its evidence read), as the
other recording tests stand it in.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from itertools import product

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status

from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueLabel,
    QueueItem,
    QueueItemNote,
)
from model_hub.models.choices import QueueItemSourceType, QueueItemStatus
from model_hub.models.develop_dataset import Cell, Column, Row
from model_hub.models.score import Score
from model_hub.tests.test_annotation_advanced_api import (
    QUEUE_URL,
    _create_label,
    _create_queue,
)
from model_hub.tests.test_ch25_annotation_collector_source_resolution import (
    _make_chspan,
    _make_project,
    _ReaderCM,
)
from model_hub.tests.test_eval_playground_call_recording_gate import (
    NO_RECORDING_LEVELS,
    RECORDING_LEVELS,
    RECORDING_URL,
    evidence_execute_for,
)
from model_hub.utils import annotation_queue_helpers as helpers
from model_hub.utils.annotation_queue_helpers import (
    SourceRecordingGate,
    SourceRecordingsUnavailable,
)
from simulate.models import CallExecution, RunTest
from simulate.utils.recording_visibility import recording_url_key
from tracer.models.observation_span import EvalLogger
from tracer.models.trace import Trace
from tracer.services.read_deadlines import ReadDeadlineExceeded
from tracer.services.simulation_recordings import (
    PageRecordingGate,
    RecordingLookupUnavailable,
    TraceEvidence,
)
from tracer.services.simulation_visibility import (
    RESOURCE_MARK_KEY,
    SIMULATION_RUN_ID_KEY,
)
from tracer.services.trajectdb import trace_detail_reads
from tracer.services.trajectdb.span_reader import TrajectDbSpan as CHSpan
from tracer.tests.test_recording_responses_tracer import DOCS_URL, _with_docs
from tracer.tests.test_recording_trace_detail_parity import (
    RUN_TEST_ID_KEY,
    _marked,
    _run,
)
from tracer.tests.test_simulation_call_recordings import (
    ALL_URLS,
    linked_attributes,
    linked_call,
)

pytestmark = pytest.mark.django_db

KINDS = ("span", "trace")
SURFACES = ("content", "export", "detail")
# An ordinary URL a collector's resource attributes hold.
ENDPOINT_URL = "https://collector.example.test/v1/traces"
RESOURCES = {"service.name": "voice-agent", "collector.endpoint": ENDPOINT_URL}


def _unkept_run(organization, workspace):
    """The test execution of a run that keeps no recordings."""
    return _run(organization, workspace, "traces")[1]


@pytest.fixture
def seed(auth_client, organization, workspace, monkeypatch):
    """Stand in for the trace store with one voice span and seed a queue with
    one item that names it (``kind`` ``span``) or its trace (``trace``).

    ``attributes`` are the span's attributes, ``resources`` its resource
    attributes; the evidence read of its trace answers from the same
    attributes and from ``evidence_resources`` (the resources by default),
    and from ``other_rows`` too, the attributes of the other spans of the
    trace. Returns the queue, the item, the span and the evidence statements
    sent.
    """

    def build(
        kind, attributes, resources=None, evidence_resources="same", other_rows=()
    ):
        project = _make_project(organization=organization, workspace=workspace)
        span = _make_chspan(project_id=project.id)
        span = CHSpan(
            **{
                **span.__dict__,
                "observation_type": "conversation",
                # The grid preview quotes the start of the input.
                "input": json.dumps(f"Replay at {RECORDING_URL}"),
                "attrs_string": dict(attributes),
                "attrs_number": {},
                "attrs_bool": {},
                "attributes_extra": "{}",
                "resource_attrs": json.dumps(resources or {}),
            }
        )
        held = resources if evidence_resources == "same" else evidence_resources
        sent: list = []
        monkeypatch.setattr(
            "tracer.services.trajectdb.span_reader.get_reader", lambda *_: _ReaderCM(span)
        )
        monkeypatch.setattr(
            "tracer.services.simulation_recordings.evidence_execute",
            evidence_execute_for(
                {
                    str(span.trace_id): [
                        (dict(attributes), {}, held),
                        *((dict(row), {}, None) for row in other_rows),
                    ]
                },
                sent=sent,
            ),
        )
        queue = AnnotationQueue.objects.get(pk=_create_queue(auth_client))
        identity = (
            {"observation_span_id": span.id}
            if kind == "span"
            else {"trace_id": span.trace_id}
        )
        item = QueueItem.objects.create(
            queue=queue,
            source_type=(
                QueueItemSourceType.OBSERVATION_SPAN.value
                if kind == "span"
                else QueueItemSourceType.TRACE.value
            ),
            organization=organization,
            workspace=workspace,
            project=project,
            status=QueueItemStatus.PENDING.value,
            **identity,
        )
        return queue, item, span, sent

    return build


def _text(value):
    return json.dumps(value, default=str)


def _unwrap(data):
    return data.get("result", data) if isinstance(data, dict) else data


def _export(auth_client, queue):
    response = auth_client.get(f"{QUEUE_URL}{queue.id}/export/")
    assert response.status_code == status.HTTP_200_OK, response.data
    (row,) = _unwrap(response.data)
    return row["source"]


def _annotate_detail(auth_client, queue, item):
    response = auth_client.get(
        f"{QUEUE_URL}{queue.id}/items/{item.id}/annotate-detail/"
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    return _unwrap(response.data)["item"]


def _served(surface, auth_client, queue, item):
    """What ``surface`` serves of ``item``, as text: the content read, the
    queue export's source, or annotate-detail's content with its preview."""
    if surface == "content":
        return _text(helpers.resolve_source_content(item))
    if surface == "export":
        return _text(_export(auth_client, queue))
    detail = _annotate_detail(auth_client, queue, item)
    return _text([detail["source_content"], detail["source_preview"]])


def _assert_withheld(text):
    for url in ALL_URLS:
        assert url not in text
    # Served in strict mode: no URL at all, the ordinary ones included.
    assert "://" not in text
    assert "customer-ended-call" in text


def _assert_served(text):
    for url in ALL_URLS:
        assert url in text
    assert DOCS_URL in text


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("kind", KINDS)
def test_an_item_of_a_run_that_keeps_no_recordings_is_served_without_them(
    seed, auth_client, organization, workspace, kind, surface, level
):
    call = linked_call(organization, workspace, level)
    queue, item, _, _ = seed(
        kind, _with_docs(linked_attributes(call.id)), resources=RESOURCES
    )

    _assert_withheld(_served(surface, auth_client, queue, item))


# Controls, which pass before the gate too and pin that it withholds only where
# the run keeps none: this test, the next, and the one on a run named in the
# resources that keeps them.
@pytest.mark.parametrize("level", RECORDING_LEVELS)
@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("kind", KINDS)
def test_an_item_of_a_run_that_keeps_recordings_is_served_with_them(
    seed, auth_client, organization, workspace, kind, surface, level
):
    call = linked_call(organization, workspace, level)
    queue, item, _, _ = seed(
        kind, _with_docs(linked_attributes(call.id)), resources=RESOURCES
    )

    text = _served(surface, auth_client, queue, item)

    _assert_served(text)
    assert ENDPOINT_URL in text


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("kind", KINDS)
def test_an_item_that_links_no_call_is_served_as_it_is(
    seed, auth_client, organization, workspace, kind, surface
):
    # The organization has a call, so the trace is read, and names none.
    linked_call(organization, workspace, "traces")
    queue, item, _, _ = seed(kind, _with_docs(linked_attributes(None)))

    _assert_served(_served(surface, auth_client, queue, item))


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("kind", KINDS)
def test_a_trace_marked_only_in_its_resources_is_withheld_too(
    seed, auth_client, organization, workspace, kind, surface
):
    # No span attribute links a call or marks the span; the mark and the run
    # it names are held in the resource attributes only.
    execution = _unkept_run(organization, workspace)
    resources = _marked(RESOURCES, {SIMULATION_RUN_ID_KEY: execution.id})
    queue, item, _, _ = seed(
        kind, _with_docs(linked_attributes(None)), resources=resources
    )

    _assert_withheld(_served(surface, auth_client, queue, item))


@pytest.mark.parametrize("kind", KINDS)
def test_a_trace_marked_in_its_resources_of_a_run_that_keeps_them_is_served(
    seed, organization, workspace, kind
):
    run_test, _ = _run(organization, workspace, "full")
    resources = _marked(RESOURCES, {RUN_TEST_ID_KEY: run_test.id})
    _, item, _, _ = seed(kind, _with_docs(linked_attributes(None)), resources=resources)

    _assert_served(_text(helpers.resolve_source_content(item)))


def test_the_spans_own_resource_marks_count_where_the_evidence_holds_none(
    seed, organization, workspace
):
    # The evidence read answers with no mark; the span the item serves holds
    # the mark and the run it names in its resource attributes.
    execution = _unkept_run(organization, workspace)
    resources = _marked(RESOURCES, {SIMULATION_RUN_ID_KEY: execution.id})
    _, item, _, _ = seed(
        "span",
        _with_docs(linked_attributes(None)),
        resources=resources,
        evidence_resources=None,
    )

    _assert_withheld(_text(helpers.resolve_source_content(item)))


def test_a_withheld_item_serves_no_marks_it_did_not_hold(seed, organization, workspace):
    # The marks are read from the resources for the verdict only.
    execution = _unkept_run(organization, workspace)
    resources = _marked(RESOURCES, {SIMULATION_RUN_ID_KEY: execution.id})
    _, item, _, _ = seed(
        "span",
        _with_docs(linked_attributes(None)),
        resources=resources,
        evidence_resources=None,
    )

    content = helpers.resolve_source_content(item)

    _assert_withheld(_text(content))
    assert RESOURCE_MARK_KEY not in content["span_attributes"]
    assert SIMULATION_RUN_ID_KEY not in content["span_attributes"]


@pytest.mark.parametrize("kind", KINDS)
def test_resource_attributes_are_not_served_raw_where_withheld(
    seed, organization, workspace, kind
):
    call = linked_call(organization, workspace, "traces")
    _, item, _, _ = seed(
        kind, _with_docs(linked_attributes(call.id)), resources=RESOURCES
    )

    content = helpers.resolve_source_content(item)

    assert ENDPOINT_URL not in _text(content)
    assert content["resource_attributes"]["service.name"] == "voice-agent"


def test_a_span_of_a_trace_another_span_links_is_withheld_with_it(
    seed, organization, workspace
):
    # The span links nothing itself; the evidence read finds another row of its
    # trace linked to a call of a run that keeps no recordings.
    call = linked_call(organization, workspace, "traces")
    _, item, _, _ = seed(
        "span",
        _with_docs(linked_attributes(None)),
        other_rows=[linked_attributes(call.id)],
    )

    _assert_withheld(_text(helpers.resolve_source_content(item)))


@pytest.mark.parametrize("surface", SURFACES)
def test_an_item_with_no_recording_verdict_is_not_served(
    seed, auth_client, organization, workspace, monkeypatch, surface
):
    call = linked_call(organization, workspace, "traces")
    queue, item, _, _ = seed("trace", _with_docs(linked_attributes(call.id)))

    def down(*_args, **_kwargs):
        raise RuntimeError("trace store unavailable")

    monkeypatch.setattr("tracer.services.simulation_recordings.evidence_execute", down)

    if surface == "content":
        with pytest.raises(SourceRecordingsUnavailable):
            helpers.resolve_source_content(item)
        return
    url = (
        f"{QUEUE_URL}{queue.id}/export/"
        if surface == "export"
        else f"{QUEUE_URL}{queue.id}/items/{item.id}/annotate-detail/"
    )
    response = auth_client.get(url)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    for recording in ALL_URLS:
        assert recording not in response.content.decode()


@pytest.mark.parametrize("surface", SURFACES)
def test_a_trace_item_whose_evidence_read_decides_nothing_is_not_served(
    seed, auth_client, organization, workspace, monkeypatch, surface
):
    # The read answers without the trace, neither read nor set aside: the item
    # has no verdict, as a span's own read of the same answer has none.
    queue, item, _, _ = seed("trace", _with_docs(linked_attributes(None)))
    monkeypatch.setattr(
        "tracer.services.simulation_recordings.read_trace_evidence",
        lambda *_args, **_kwargs: TraceEvidence(),
    )

    if surface == "content":
        with pytest.raises(SourceRecordingsUnavailable):
            helpers.resolve_source_content(item)
        return
    url = (
        f"{QUEUE_URL}{queue.id}/export/"
        if surface == "export"
        else f"{QUEUE_URL}{queue.id}/items/{item.id}/annotate-detail/"
    )
    response = auth_client.get(url)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    for recording in ALL_URLS:
        assert recording not in response.content.decode()


def test_a_gate_built_to_withhold_serves_an_item_with_no_verdict_withheld(
    seed, organization, workspace, monkeypatch
):
    call = linked_call(organization, workspace, "traces")
    _, item, _, _ = seed("span", _with_docs(linked_attributes(call.id)))

    def down(*_args, **_kwargs):
        raise RuntimeError("trace store unavailable")

    monkeypatch.setattr("tracer.services.simulation_recordings.evidence_execute", down)

    content = helpers.resolve_source_content(
        item, recording_gate=SourceRecordingGate(unavailable="withhold")
    )

    _assert_withheld(_text(content))


def test_the_evidence_of_a_trace_is_read_once_for_every_item_of_a_request(
    seed, organization, workspace
):
    call = linked_call(organization, workspace, "traces")
    queue, span_item, span, sent = seed("span", _with_docs(linked_attributes(call.id)))
    trace_item = QueueItem.objects.create(
        queue=queue,
        source_type=QueueItemSourceType.TRACE.value,
        trace_id=span.trace_id,
        organization=organization,
        workspace=workspace,
        project=span_item.project,
        status=QueueItemStatus.PENDING.value,
    )
    gate = SourceRecordingGate()

    helpers.resolve_source_content(span_item, recording_gate=gate)
    after_one = len(sent)
    helpers.resolve_source_content(trace_item, recording_gate=gate)

    assert after_one > 0
    assert len(sent) == after_one


def test_a_primed_gate_has_read_the_evidence_of_every_item_before_they_are_served(
    seed, organization, workspace
):
    call = linked_call(organization, workspace, "traces")
    queue, span_item, span, sent = seed("span", _with_docs(linked_attributes(call.id)))
    trace_item = QueueItem.objects.create(
        queue=queue,
        source_type=QueueItemSourceType.TRACE.value,
        trace_id=span.trace_id,
        organization=organization,
        workspace=workspace,
        project=span_item.project,
        status=QueueItemStatus.PENDING.value,
    )
    items = [span_item, trace_item]
    gate = SourceRecordingGate()

    gate.prime(items, helpers.CollectorSourceCache.for_items(items))
    primed = len(sent)
    served = [
        helpers.resolve_source_content(item, recording_gate=gate) for item in items
    ]

    assert primed > 0
    assert len(sent) == primed
    for content in served:
        _assert_withheld(_text(content))


def _listed_preview(auth_client, queue):
    """The ``source_preview`` the item list serves for the one item of ``queue``."""
    response = auth_client.get(f"{QUEUE_URL}{queue.id}/items/")
    assert response.status_code == status.HTTP_200_OK, response.data
    data = _unwrap(response.data)
    results = data["results"] if isinstance(data, dict) else data
    (row,) = results
    return row["source_preview"]


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
@pytest.mark.parametrize("kind", KINDS)
def test_the_item_list_preview_of_a_run_that_keeps_no_recordings_holds_no_url(
    seed, auth_client, organization, workspace, kind, level
):
    call = linked_call(organization, workspace, level)
    queue, _, _, _ = seed(
        kind, _with_docs(linked_attributes(call.id)), resources=RESOURCES
    )

    preview = _listed_preview(auth_client, queue)

    assert "://" not in _text(preview)
    assert preview["name"]


@pytest.mark.parametrize("level", RECORDING_LEVELS)
@pytest.mark.parametrize("kind", KINDS)
def test_the_item_list_preview_of_a_run_that_keeps_recordings_is_served_as_it_is(
    seed, auth_client, organization, workspace, kind, level
):
    call = linked_call(organization, workspace, level)
    queue, _, _, _ = seed(
        kind, _with_docs(linked_attributes(call.id)), resources=RESOURCES
    )

    assert RECORDING_URL in _text(_listed_preview(auth_client, queue))


@pytest.mark.parametrize("kind", KINDS)
def test_the_item_list_preview_with_no_recording_verdict_holds_no_url(
    seed, auth_client, organization, workspace, monkeypatch, kind
):
    call = linked_call(organization, workspace, "traces")
    queue, _, _, _ = seed(kind, _with_docs(linked_attributes(call.id)))

    def down(*_args, **_kwargs):
        raise RuntimeError("trace store unavailable")

    monkeypatch.setattr("tracer.services.simulation_recordings.evidence_execute", down)

    assert "://" not in _text(_listed_preview(auth_client, queue))


def test_a_stored_item_preview_is_served_as_its_content_is(
    seed, auth_client, organization, workspace
):
    call = linked_call(organization, workspace, "traces")
    queue, item, span, _ = seed("span", _with_docs(linked_attributes(call.id)))
    # A preview stored when the item was added, which quotes the input.
    item.source_preview = helpers._span_preview_payload(span)
    item.save(update_fields=["source_preview"])

    assert "://" not in _text(_listed_preview(auth_client, queue))


def test_a_span_naming_no_call_of_the_organization_is_served_with_no_url(
    seed, organization, workspace
):
    linked_call(organization, workspace, "full")
    _, item, _, _ = seed("span", _with_docs(linked_attributes(uuid.uuid4())))

    content = helpers.resolve_source_content(item)

    # The link cannot be checked, so no URL is served, recording or not.
    assert "://" not in _text(content)
    assert content["span_attributes"]["docs.note"].strip() != ""


@pytest.mark.parametrize(
    "source_type",
    [QueueItemSourceType.OBSERVATION_SPAN.value, QueueItemSourceType.TRACE.value],
)
def test_a_span_or_trace_preview_passes_only_after_its_content_was_kept(source_type):
    # An item whose content the gate never decided (an error before or in
    # ``serve``) never passes its preview through: it is served with no URL.
    gate = SourceRecordingGate()
    item = type("Item", (), {"id": uuid.uuid4(), "source_type": source_type})()
    preview = {"input_preview": f"see {RECORDING_URL}", "name": "call"}

    undecided = gate.preview(item, dict(preview))

    assert "://" not in json.dumps(undecided)
    assert undecided["name"] == "call"


def test_a_preview_of_another_source_type_is_served_as_it_is():
    gate = SourceRecordingGate()
    item = type(
        "Item",
        (),
        {"id": uuid.uuid4(), "source_type": QueueItemSourceType.DATASET_ROW.value},
    )()
    preview = {"input_preview": f"see {RECORDING_URL}"}

    assert gate.preview(item, dict(preview)) == preview


@pytest.mark.parametrize(
    "source_type",
    [QueueItemSourceType.OBSERVATION_SPAN.value, QueueItemSourceType.TRACE.value],
)
def test_a_kept_items_preview_keeps_its_urls(source_type, monkeypatch):
    # The span gate keeps the content (returns it unchanged), so the item's
    # preview is served as it is, URLs included.
    monkeypatch.setattr(
        "model_hub.utils.eval_playground_span_context.span_for_run",
        lambda span, *_args, **_kwargs: span,
    )
    gate = SourceRecordingGate()
    item = type("Item", (), {"id": uuid.uuid4(), "source_type": source_type})()
    content = {"span_attributes": {}, "metadata": {}}
    preview = {"input_preview": f"see {RECORDING_URL}", "name": "call"}

    assert gate.serve(item, content) is content
    assert gate.preview(item, dict(preview)) == preview


class _PageReaderCM(_ReaderCM):
    """The trace store's reader holding several spans, each read by its id."""

    def __init__(self, spans):
        super().__init__(None)
        self._by_id = {str(span.id): span for span in spans}

    def get(self, span_id, *, project_id=None, project_ids=None):
        self.get_calls.append(str(span_id))
        span = self._by_id.get(str(span_id))
        if span is None:
            return None
        if project_ids is not None and str(span.project_id) not in project_ids:
            return None
        return span

    def list_by_ids(self, span_ids, *, project_id=None, **_):
        found = [self._by_id.get(str(span_id)) for span_id in span_ids]
        return [
            span
            for span in found
            if span is not None
            and (project_id is None or str(span.project_id) == str(project_id))
        ]


def _seed_page(auth_client, organization, workspace, monkeypatch, name, size, call):
    """A queue of ``size`` span items, each on a trace of its own and linked to
    ``call`` (or to its own call where ``call`` is a list of ``size`` calls),
    with the trace store stood in for. Returns the queue and the evidence
    statements sent."""
    project = _make_project(organization=organization, workspace=workspace)
    calls = call if isinstance(call, list) else [call] * size
    attributes = [_with_docs(linked_attributes(linked.id)) for linked in calls]
    spans = [
        CHSpan(
            **{
                **_make_chspan(project_id=project.id).__dict__,
                "observation_type": "conversation",
                "input": json.dumps(f"Replay at {RECORDING_URL}"),
                "attrs_string": dict(attributes[index]),
                "attrs_number": {},
                "attrs_bool": {},
                "attributes_extra": "{}",
                "resource_attrs": json.dumps({}),
            }
        )
        for index in range(size)
    ]
    sent: list = []
    monkeypatch.setattr(
        "tracer.services.trajectdb.span_reader.get_reader", lambda *_: _PageReaderCM(spans)
    )
    monkeypatch.setattr(
        "tracer.services.simulation_recordings.evidence_execute",
        evidence_execute_for(
            {
                str(span.trace_id): [(dict(attributes[index]), {}, None)]
                for index, span in enumerate(spans)
            },
            sent=sent,
        ),
    )
    queue = AnnotationQueue.objects.get(pk=_create_queue(auth_client, name=name))
    for span in spans:
        QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
            observation_span_id=span.id,
            organization=organization,
            workspace=workspace,
            project=project,
            status=QueueItemStatus.PENDING.value,
        )
    return queue, sent


def _list_page(auth_client, queue):
    """The rows the item list serves for ``queue`` and the statements the
    request sent to Postgres."""
    with CaptureQueriesContext(connection) as captured:
        response = auth_client.get(f"{QUEUE_URL}{queue.id}/items/")
    assert response.status_code == status.HTTP_200_OK, response.data
    data = _unwrap(response.data)
    rows = data["results"] if isinstance(data, dict) else data
    return rows, [query["sql"] for query in captured.captured_queries]


def test_the_item_list_reads_the_traces_of_a_page_at_once(
    auth_client, organization, workspace, monkeypatch
):
    trace_table = f'"{Trace._meta.db_table}"'
    run_table = f'"{RunTest._meta.db_table}"'
    call_table = f'"{CallExecution._meta.db_table}"'
    counts = {}
    for size in (2, 5):
        # Each item links a call of its own, so lookups made per item cost
        # more for 5 items than for 2.
        calls = [linked_call(organization, workspace, "traces") for _ in range(size)]
        queue, sent = _seed_page(
            auth_client,
            organization,
            workspace,
            monkeypatch,
            f"Page of {size}",
            size,
            calls,
        )

        rows, statements = _list_page(auth_client, queue)

        assert len(rows) == size
        for row in rows:
            assert "://" not in _text(row["source_preview"])
        counts[size] = {
            "trace rows": sum(trace_table in sql for sql in statements),
            "evidence statements": len(sent),
            "organization checks": sum(run_table in sql for sql in statements),
            "call lookups": sum(call_table in sql for sql in statements),
        }

    # A page costs what a page costs, not what each of its items costs: the
    # trace rows are one query, the evidence is the batched read's statements,
    # and the organization and the page's calls are asked once. Per-item reads
    # of the trace row, of the evidence or of the calls the items link fail the
    # equality, as 5 items then cost more than 2.
    assert counts[2] == counts[5]
    assert counts[5]["trace rows"] == 1
    assert counts[5]["evidence statements"] > 0
    # The page's calls are asked, so the equality above is not of two zeros.
    assert counts[5]["call lookups"] > 0


def test_the_item_list_preview_is_scrubbed_when_the_verdict_runs_out_of_time(
    seed, auth_client, organization, workspace, monkeypatch
):
    call = linked_call(organization, workspace, "traces")
    queue, _, _, _ = seed(
        "span", _with_docs(linked_attributes(call.id)), resources=RESOURCES
    )
    asked: list = []

    def out_of_time(*_args, **_kwargs):
        asked.append(1)
        raise ReadDeadlineExceeded("read deadline exceeded")

    monkeypatch.setattr(
        "tracer.services.simulation_recordings.evidence_execute", out_of_time
    )
    # The gate cannot tell its two modes apart from the response (a gate that
    # raises is caught where the preview is served, and serves the same scrubbed
    # preview), so the list's gate is recorded as it is built.
    built: list = []

    class _RecordedGate(SourceRecordingGate):
        def __init__(self, **kwargs):
            built.append(kwargs)
            super().__init__(**kwargs)

    monkeypatch.setattr(
        "model_hub.serializers.annotation_queues.SourceRecordingGate", _RecordedGate
    )

    # The list does not fail (a gate that let the error out answers 500, which
    # the status assertion in the helper catches), and the preview, which
    # quotes the input holding a recording URL, holds no URL at all (a list
    # that served the preview ungated fails the last assertion).
    preview = _listed_preview(auth_client, queue)

    assert asked
    assert preview["name"]
    assert "://" not in _text(preview)
    # The list builds one gate, in withhold mode with the list's wall: a gate
    # built in raise mode, or with the default evidence wall, fails here.
    assert built == [
        {
            "unavailable": "withhold",
            "wall_ms": helpers.SOURCE_RECORDING_LIST_WALL_MS,
        }
    ]


class _LeanRootReaderCM(_ReaderCM):
    """The trace store's reader as it reads a trace's roots without
    ``include_heavy``: with no resource attributes."""

    def roots_by_trace_ids(self, trace_ids, *, include_heavy=False, **kwargs):
        roots = super().roots_by_trace_ids(
            trace_ids, include_heavy=include_heavy, **kwargs
        )
        if include_heavy:
            return roots
        return [replace(root, resource_attrs="") for root in roots]


@pytest.mark.parametrize("surface", SURFACES)
def test_a_trace_marked_only_in_its_root_resources_is_withheld_with_no_call(
    seed, auth_client, organization, workspace, monkeypatch, surface
):
    # The organization has a run that keeps no recordings and no call, and the
    # trace's root is read without its resource attributes, which alone hold
    # the mark and the run it names: only the evidence of the trace finds it.
    run_test, _ = _run(organization, workspace, "traces", calls=0)
    resources = _marked(RESOURCES, {RUN_TEST_ID_KEY: run_test.id})
    queue, item, span, _ = seed(
        "trace", _with_docs(linked_attributes(None)), resources=resources
    )
    monkeypatch.setattr(
        "tracer.services.trajectdb.span_reader.get_reader", lambda *_: _LeanRootReaderCM(span)
    )

    _assert_withheld(_served(surface, auth_client, queue, item))


def test_an_export_trace_set_aside_by_the_page_budget_is_read_on_its_own(
    auth_client, organization, workspace, monkeypatch
):
    # Two traces of one row each do not fit a page budget of one row, so the
    # export's read sets one aside; its own read fits, and its run keeps its
    # recordings, so both items are served with them.
    call = linked_call(organization, workspace, "full")
    queue, sent = _seed_page(
        auth_client, organization, workspace, monkeypatch, "Export page", 2, call
    )
    monkeypatch.setattr("tracer.services.simulation_recordings.EVIDENCE_PAGE_ROWS", 1)

    response = auth_client.get(f"{QUEUE_URL}{queue.id}/export/")

    assert response.status_code == status.HTTP_200_OK, response.data
    rows = _unwrap(response.data)
    assert len(rows) == 2
    for row in rows:
        assert RECORDING_URL in _text(row["source"])
    named = [
        set(product(params["ev_key_projects"], params["ev_key_traces"]))
        for _sql, params, _settings, _timeout in sent
    ]
    set_aside = min(set().union(*named))
    # The page read named the set-aside trace, and its own read named it again.
    assert sum(set_aside in pairs for pairs in named) >= 2


def _item_with_eval_text(
    seed, organization, workspace, level, kind="span", quoted=RECORDING_URL
):
    """A span or trace item (``kind``) linked to a call of a run at ``level``,
    whose span holds an eval whose explanation and error quote ``quoted``."""
    call = linked_call(organization, workspace, level)
    queue, item, span, _ = seed(kind, _with_docs(linked_attributes(call.id)))
    # The project's live trace row owns the eval.
    Trace.no_workspace_objects.create(
        id=uuid.UUID(str(span.trace_id)), project=item.project
    )
    EvalLogger.objects.create(
        observation_span_id=span.id,
        trace_id=span.trace_id,
        eval_type_id="toxicity",
        output_float=0.1,
        eval_explanation=f"Listened to {quoted} to grade it",
        error=True,
        error_message=f"Could not fetch {quoted}",
    )
    return queue, item


def _assert_eval_text(text, kept, url=RECORDING_URL):
    assert "toxicity" in text
    if kept:
        assert url in text
    else:
        assert "://" not in text
        assert "Listened to" in text


def _dataset_export(auth_client, queue, item, name, mapping):
    """Export the completed ``item`` of ``queue`` to a new dataset with the
    columns of ``mapping`` (field id, column name) and return the dataset id."""
    item.status = QueueItemStatus.COMPLETED.value
    item.save(update_fields=["status"])
    response = auth_client.post(
        f"{QUEUE_URL}{queue.id}/export-to-dataset/",
        {
            "dataset_name": name,
            "column_mapping": [
                {"field": field, "column": column} for field, column in mapping
            ],
        },
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    return _unwrap(response.data)["dataset_id"]


def _cell_text(dataset_id, column):
    cell = Cell.objects.get(
        row__dataset_id=dataset_id, column__name=column, deleted=False
    )
    return cell.value if isinstance(cell.value, str) else _text(cell.value)


@pytest.mark.parametrize(("level", "kept"), [("traces", False), ("full", True)])
@pytest.mark.parametrize("kind", KINDS)
def test_the_export_serves_an_items_eval_text_as_its_content(
    seed, auth_client, organization, workspace, kind, level, kept
):
    # The trace item is the one that fails if only a span's eval text is cut.
    queue, _ = _item_with_eval_text(seed, organization, workspace, level, kind)

    response = auth_client.get(f"{QUEUE_URL}{queue.id}/export/")

    assert response.status_code == status.HTTP_200_OK, response.data
    (row,) = _unwrap(response.data)
    _assert_eval_text(_text(row["evals"]), kept)


@pytest.mark.parametrize(("level", "kept"), [("traces", False), ("full", True)])
@pytest.mark.parametrize("kind", KINDS)
def test_the_dataset_export_writes_an_items_eval_text_as_its_content(
    seed, auth_client, organization, workspace, kind, level, kept
):
    queue, item = _item_with_eval_text(seed, organization, workspace, level, kind)

    dataset_id = _dataset_export(
        auth_client,
        queue,
        item,
        f"Evals of {kind} at {level}",
        [("eval_metrics", "evals")],
    )

    _assert_eval_text(_cell_text(dataset_id, "evals"), kept)


@pytest.mark.parametrize("kind", KINDS)
def test_the_dataset_export_writes_an_item_with_no_verdict_eval_text_with_no_url(
    seed, auth_client, organization, workspace, monkeypatch, kind
):
    # The run keeps its recordings, so only the missing verdict can withhold
    # the item: the export is written withheld, not stopped, and the eval text
    # it quotes holds no URL.
    queue, item = _item_with_eval_text(seed, organization, workspace, "full", kind)

    def down(*_args, **_kwargs):
        raise RuntimeError("trace store unavailable")

    monkeypatch.setattr("tracer.services.simulation_recordings.evidence_execute", down)

    dataset_id = _dataset_export(
        auth_client,
        queue,
        item,
        f"No verdict of {kind}",
        [("eval_metrics", "evals")],
    )

    _assert_eval_text(_cell_text(dataset_id, "evals"), False)


# A URL the eval text quotes that the span does not hold.
EVAL_ONLY_URL = "https://evals.example.test/only-in-the-eval"


@pytest.mark.parametrize(("level", "kept"), [("traces", False), ("full", True)])
def test_a_url_only_the_eval_text_holds_is_cut_for_a_withheld_item_only(
    seed, auth_client, organization, workspace, level, kept
):
    queue, _ = _item_with_eval_text(
        seed, organization, workspace, level, quoted=EVAL_ONLY_URL
    )

    response = auth_client.get(f"{QUEUE_URL}{queue.id}/export/")

    assert response.status_code == status.HTTP_200_OK, response.data
    (row,) = _unwrap(response.data)
    _assert_eval_text(_text(row["evals"]), kept, EVAL_ONLY_URL)


# The recording URL of a call that its span does not hold, and one held only in
# the metadata of the span's trace row, both under a key that names a recording.
CALL_ONLY_URL = "https://recordings.example.test/held-by-the-call-only.wav"
TRACE_ROW_URL = "https://recordings.example.test/held-by-the-trace-row-only.wav"


def test_the_urls_a_withheld_item_is_cut_of_are_those_its_span_detail_cuts(
    seed, organization, workspace, monkeypatch
):
    call = linked_call(organization, workspace, "traces")
    CallExecution._base_manager.filter(pk=call.pk).update(recording_url=CALL_ONLY_URL)
    _, item, span, _ = seed("span", _with_docs(linked_attributes(call.id)))
    Trace.no_workspace_objects.create(
        id=uuid.UUID(str(span.trace_id)),
        project=item.project,
        metadata={"recording_url": TRACE_ROW_URL},
    )
    cut_of: list = []
    quoted = trace_detail_reads.without_quoted_recordings

    def spy(value, urls):
        cut_of.append(urls)
        return quoted(value, urls)

    monkeypatch.setattr(trace_detail_reads, "without_quoted_recordings", spy)
    gate = SourceRecordingGate()

    content = helpers.resolve_source_content(item, recording_gate=gate)
    cut_of.clear()
    gate.served_text(item, {"explanation": "plain words"})

    # The item is withheld, and its text is cut of the span's own recordings,
    # of the withheld call's own and of the trace row's, which the span does
    # not hold, as the span detail cuts them.
    assert "://" not in _text(content["span_attributes"]["docs.note"])
    (urls,) = cut_of
    assert recording_url_key(RECORDING_URL) in urls
    assert recording_url_key(CALL_ONLY_URL) in urls
    assert recording_url_key(TRACE_ROW_URL) in urls


def test_an_item_served_both_kept_and_withheld_is_not_kept(monkeypatch):
    gate = SourceRecordingGate()
    item = type(
        "Item",
        (),
        {"id": uuid.uuid4(), "source_type": QueueItemSourceType.OBSERVATION_SPAN.value},
    )()
    content = {"span_attributes": {}, "metadata": {}}
    monkeypatch.setattr(
        "model_hub.utils.eval_playground_span_context.span_for_run",
        lambda span, *_args, **_kwargs: span,
    )
    assert gate.serve(item, content) is content
    # Served again, the span is withheld this time.
    monkeypatch.setattr(
        "model_hub.utils.eval_playground_span_context.span_for_run",
        lambda span, *_args, **_kwargs: dict(span),
    )
    gate.serve(item, content)

    served = gate.evals(item, {"explanation": f"Listened to {RECORDING_URL}"})
    preview = gate.preview(item, {"input_preview": f"see {RECORDING_URL}"})

    assert "://" not in _text(served)
    assert "Listened to" in _text(served)
    # Its preview is not kept either.
    assert "://" not in _text(preview)


# What the annotators wrote beside an item, each quoting a URL of its own.
ANNOTATION_URLS = {
    "value": "https://notes.example.test/value",
    "score notes": "https://notes.example.test/score-notes",
    "item notes": "https://notes.example.test/item-notes",
    "review notes": "https://notes.example.test/review-notes",
}


def _quoted(field):
    return f"Checked {ANNOTATION_URLS[field]} twice"


def _annotated_item(seed, organization, workspace, level, kind):
    """A span or trace item (``kind``) linked to a call of a run at ``level``,
    annotated by a text label whose value and notes, the item's notes and its
    review notes each quote a URL of their own. Returns the queue, the item and
    the label."""
    call = linked_call(organization, workspace, level)
    queue, item, span, _ = seed(kind, _with_docs(linked_attributes(call.id)))
    label = _create_label(organization, workspace, name="Remark", label_type="text")
    AnnotationQueueLabel.objects.create(queue=queue, label=label, order=1)
    source = (
        {
            "source_type": QueueItemSourceType.OBSERVATION_SPAN.value,
            "observation_span_id": span.id,
        }
        if kind == "span"
        else {
            "source_type": QueueItemSourceType.TRACE.value,
            "trace_id": span.trace_id,
        }
    )
    Score.objects.create(
        queue_item=item,
        label=label,
        value={"text": _quoted("value")},
        notes=_quoted("score notes"),
        organization=organization,
        workspace=workspace,
        **source,
    )
    QueueItemNote.objects.create(
        queue_item=item,
        notes=_quoted("item notes"),
        organization=organization,
        workspace=workspace,
    )
    item.review_notes = _quoted("review notes")
    item.save(update_fields=["review_notes"])
    return queue, item, label


def _assert_annotation_text(text, fields, kept):
    """``text`` quotes the URLs of ``fields`` as written where ``kept``, and
    holds no URL at all, its words left, otherwise."""
    assert "Checked" in text
    for field in fields:
        assert (ANNOTATION_URLS[field] in text) is kept
    if not kept:
        assert "://" not in text


@pytest.mark.parametrize(("level", "kept"), [("traces", False), ("full", True)])
@pytest.mark.parametrize("kind", KINDS)
def test_the_export_serves_the_annotators_text_as_the_items_content(
    seed, auth_client, organization, workspace, kind, level, kept
):
    # A score's notes and a text label's value (both in "annotations" and in
    # "annotation_metrics"), the item's notes and its review notes.
    queue, _, _ = _annotated_item(seed, organization, workspace, level, kind)

    response = auth_client.get(f"{QUEUE_URL}{queue.id}/export/")

    assert response.status_code == status.HTTP_200_OK, response.data
    (row,) = _unwrap(response.data)
    for scores in (row["annotations"], row["annotation_metrics"]):
        _assert_annotation_text(_text(scores), ("value", "score notes"), kept)
    _assert_annotation_text(_text(row["item_notes"]), ("item notes",), kept)
    _assert_annotation_text(_text(row["review"]), ("review notes",), kept)


@pytest.mark.parametrize(("level", "kept"), [("traces", False), ("full", True)])
@pytest.mark.parametrize("kind", KINDS)
def test_the_dataset_export_writes_the_annotators_text_as_the_items_content(
    seed, auth_client, organization, workspace, kind, level, kept
):
    queue, item, label = _annotated_item(seed, organization, workspace, level, kind)
    scores = ("value", "score notes")
    # Each column and the text it is written from.
    columns = {
        "label value": (f"label:{label.id}:value", ("value",)),
        "label notes": (f"label:{label.id}:notes", ("score notes",)),
        "label record": (f"label:{label.id}:annotation", scores),
        "slot value": (f"label:{label.id}:slot:1:value", ("value",)),
        "slot notes": (f"label:{label.id}:slot:1:notes", ("score notes",)),
        "slot record": (f"label:{label.id}:slot:1:annotation", scores),
        "metrics": ("annotation_metrics", scores),
        "item notes": ("item_notes", ("item notes",)),
        "review notes": ("review_notes", ("review notes",)),
    }

    dataset_id = _dataset_export(
        auth_client,
        queue,
        item,
        f"Annotations of {kind} at {level}",
        [(field, column) for column, (field, _) in columns.items()],
    )

    for column, (_, fields) in columns.items():
        _assert_annotation_text(_cell_text(dataset_id, column), fields, kept)
    metadata = Row.objects.get(dataset_id=dataset_id).metadata
    _assert_annotation_text(_text(metadata["annotations"]), scores, kept)
    _assert_annotation_text(_text(metadata["review"]), ("review notes",), kept)


def test_export_fields_read_the_traces_of_their_samples_at_once(
    auth_client, organization, workspace, monkeypatch
):
    sent_by_size = {}
    for size in (2, 5):
        calls = [linked_call(organization, workspace, "traces") for _ in range(size)]
        queue, sent = _seed_page(
            auth_client,
            organization,
            workspace,
            monkeypatch,
            f"Fields of {size}",
            size,
            calls,
        )

        response = auth_client.get(f"{QUEUE_URL}{queue.id}/export-fields/")

        assert response.status_code == status.HTTP_200_OK, response.data
        sent_by_size[size] = len(sent)

    # One batched evidence read for the samples, not one per sample.
    assert sent_by_size[2] == sent_by_size[5] > 0


def test_the_item_list_reads_the_evidence_under_its_own_wall(
    auth_client, organization, workspace, monkeypatch
):
    from tracer.services import simulation_recordings

    walls: list = []
    read = simulation_recordings.read_trace_evidence

    def recorded(*args, **kwargs):
        walls.append(kwargs["deadline"].total_ms)
        return read(*args, **kwargs)

    monkeypatch.setattr(
        "tracer.services.simulation_recordings.read_trace_evidence", recorded
    )
    call = linked_call(organization, workspace, "traces")
    queue, _ = _seed_page(
        auth_client, organization, workspace, monkeypatch, "List wall", 2, call
    )

    _list_page(auth_client, queue)

    assert walls
    assert set(walls) == {helpers.SOURCE_RECORDING_LIST_WALL_MS}


# A recording URL held as a dict key of an eval value, one held as a key of JSON
# text, and one held as the key of a span attribute.
EVAL_KEY_URL = "https://recordings.example.test/key-call.wav"
TEXT_KEY_URL = "https://recordings.example.test/text-key.wav"
ATTR_KEY_URL = "https://recordings.example.test/attr-key.wav"


def _item_with_eval_fields(seed, organization, workspace, level, kind, **fields):
    """A span or trace item (``kind``) linked to a call of a run at ``level``,
    whose span holds an eval made with the ``EvalLogger`` ``fields``."""
    call = linked_call(organization, workspace, level)
    queue, item, span, _ = seed(kind, _with_docs(linked_attributes(call.id)))
    Trace.no_workspace_objects.create(
        id=uuid.UUID(str(span.trace_id)), project=item.project
    )
    EvalLogger.objects.create(
        observation_span_id=span.id,
        trace_id=span.trace_id,
        eval_type_id="toxicity",
        output_float=0.1,
        **fields,
    )
    return queue, item


def _served_eval_text(auth_client, queue, item, surface):
    """The evals of ``item`` as text, as the queue export (``export``) or the
    dataset export of the item (``dataset``) serves them."""
    if surface == "export":
        response = auth_client.get(f"{QUEUE_URL}{queue.id}/export/")
        assert response.status_code == status.HTTP_200_OK, response.data
        (row,) = _unwrap(response.data)
        return _text(row["evals"])
    dataset_id = _dataset_export(
        auth_client, queue, item, f"Evals of {item.id}", [("eval_metrics", "evals")]
    )
    return _cell_text(dataset_id, "evals")


def _assert_eval_key_text(text, kept, url):
    assert "toxicity" in text
    if kept:
        assert url in text
    else:
        assert "://" not in text


# Pins recording_visibility._container_without_urls (a key that holds a URL is
# left out) as served_text reaches it (annotation_queue_helpers, the
# without_urls call of SourceRecordingGate.served_text). It fails if the eval
# values skip without_urls or if the key walk is removed.
@pytest.mark.parametrize(("level", "kept"), [("traces", False), ("full", True)])
@pytest.mark.parametrize("surface", ("export", "dataset"))
@pytest.mark.parametrize("kind", KINDS)
def test_a_url_held_as_a_key_of_an_eval_value_is_cut_for_a_withheld_item_only(
    seed, auth_client, organization, workspace, kind, surface, level, kept
):
    queue, item = _item_with_eval_fields(
        seed,
        organization,
        workspace,
        level,
        kind,
        results_explanation={EVAL_KEY_URL: "listened"},
    )

    text = _served_eval_text(auth_client, queue, item, surface)

    _assert_eval_key_text(text, kept, EVAL_KEY_URL)
    if kept:
        assert "listened" in text


# Pins recording_visibility._text_without_urls and _container_without_urls (JSON
# held as text is read, and an entry whose key holds a URL is left out). It
# fails if the eval values skip without_urls or if the key walk is removed.
@pytest.mark.parametrize(("level", "kept"), [("traces", False), ("full", True)])
@pytest.mark.parametrize("surface", ("export", "dataset"))
@pytest.mark.parametrize("kind", KINDS)
def test_a_url_held_as_a_key_of_json_text_in_an_eval_is_cut_for_a_withheld_item_only(
    seed, auth_client, organization, workspace, kind, surface, level, kept
):
    queue, item = _item_with_eval_fields(
        seed,
        organization,
        workspace,
        level,
        kind,
        eval_explanation=json.dumps({TEXT_KEY_URL: "x"}),
    )

    text = _served_eval_text(auth_client, queue, item, surface)

    _assert_eval_key_text(text, kept, TEXT_KEY_URL)


def _export_fields(auth_client, queue):
    response = auth_client.get(f"{QUEUE_URL}{queue.id}/export-fields/")
    assert response.status_code == status.HTTP_200_OK, response.data
    return _unwrap(response.data)["fields"]


# Pins the key walk of without_urls as the attribute fields are built from the
# served sample contents (_build_annotation_queue_export_fields reads
# resolve_source_content, which serves a withheld span through
# SourceRecordingGate.serve and span_for_run). It fails if the key walk is
# removed: the withheld span would serve the key, and the field id, the column
# and the dataset column name would hold it.
@pytest.mark.parametrize(("level", "kept"), [("traces", False), ("full", True)])
@pytest.mark.parametrize("kind", KINDS)
def test_a_url_held_as_a_span_attribute_key_is_no_export_field_of_a_withheld_item(
    seed, auth_client, organization, workspace, kind, level, kept
):
    call = linked_call(organization, workspace, level)
    attributes = {**_with_docs(linked_attributes(call.id)), ATTR_KEY_URL: "1"}
    queue, item, _, _ = seed(kind, attributes)

    fields = _export_fields(auth_client, queue)

    ids = {field["id"] for field in fields}
    # The attributes the span still serves are offered either way.
    assert "attr:span_attributes.call.status" in ids
    # The key is offered for a kept item, so the withheld case is not vacuous.
    assert (f"attr:span_attributes.{ATTR_KEY_URL}" in ids) is kept
    if not kept:
        assert "://" not in _text(fields)
        _assert_withheld(_served("export", auth_client, queue, item))
    offered = [
        (field["id"], field["column"])
        for field in fields
        if field["id"].startswith("attr:")
    ]
    dataset_id = _dataset_export(
        auth_client, queue, item, f"Attributes of {kind} at {level}", offered
    )
    columns = Column.objects.filter(dataset_id=dataset_id, deleted=False)
    names = [column.name for column in columns]
    assert any(ATTR_KEY_URL in name for name in names) is kept
    if not kept:
        assert all("://" not in name for name in names)


# Pins annotation_queues.export_to_dataset, where eval_metrics of the item's
# runtime is the gate's evals (recording_gate.evals) and
# _resolve_export_field_value reads an "eval:" field from it
# (_eval_export_value). It fails if that runtime value is read from
# eval_metrics_by_item as it was stored.
@pytest.mark.parametrize(("level", "kept"), [("traces", False), ("full", True)])
@pytest.mark.parametrize("kind", KINDS)
def test_the_dataset_export_writes_an_eval_field_cell_as_the_items_content(
    seed, auth_client, organization, workspace, kind, level, kept
):
    queue, item = _item_with_eval_text(seed, organization, workspace, level, kind)
    offered = {field["id"]: field for field in _export_fields(auth_client, queue)}
    field = offered["eval:toxicity:explanation"]

    dataset_id = _dataset_export(
        auth_client,
        queue,
        item,
        f"Eval cells of {kind} at {level}",
        [(field["id"], field["column"])],
    )

    text = _cell_text(dataset_id, field["column"])
    assert "Listened to" in text
    if kept:
        assert RECORDING_URL in text
    else:
        assert "://" not in text


# Pins annotation_queues.export (the csv branch writes review.notes and the
# annotations' notes and values, which the gate served as the item's content).
# It fails if those are written from the stored scores and review notes. The
# csv holds the annotators' text only (no source, no evals), so the kept control
# is their quoted URLs.
@pytest.mark.parametrize(("level", "kept"), [("traces", False), ("full", True)])
@pytest.mark.parametrize("kind", KINDS)
def test_the_csv_export_writes_the_annotators_text_as_the_items_content(
    seed, auth_client, organization, workspace, kind, level, kept
):
    queue, _, _ = _annotated_item(seed, organization, workspace, level, kind)

    response = auth_client.get(
        f"{QUEUE_URL}{queue.id}/export/", {"export_format": "csv"}
    )

    assert response.status_code == status.HTTP_200_OK
    _assert_annotation_text(
        response.content.decode(), ("value", "score notes", "review notes"), kept
    )


# Pins annotation_queue_helpers.SourceRecordingGate._withheld_urls, which
# answers where the gate it builds cannot look up its calls (the except
# RecordingLookupUnavailable branch), and served_text, which still cuts every
# URL the text holds. It fails if that except is removed (the lookup error then
# leaves the export).
@pytest.mark.parametrize("surface", ("export", "dataset"))
@pytest.mark.parametrize("kind", KINDS)
def test_a_withheld_item_whose_call_urls_cannot_be_looked_up_is_served_with_no_url(
    seed, auth_client, organization, workspace, monkeypatch, kind, surface
):
    queue, item = _item_with_eval_text(seed, organization, workspace, "traces", kind)
    inside: list = []
    raised: list = []
    withheld_urls = helpers.SourceRecordingGate._withheld_urls
    call_urls = PageRecordingGate.call_urls

    def scoped(self, *args, **kwargs):
        # Only the gate that cuts the text served beside the item.
        inside.append(True)
        try:
            return withheld_urls(self, *args, **kwargs)
        finally:
            inside.pop()

    def down(self, *args, **kwargs):
        if inside:
            raised.append(True)
            raise RecordingLookupUnavailable("recording lookup unavailable")
        return call_urls(self, *args, **kwargs)

    monkeypatch.setattr(helpers.SourceRecordingGate, "_withheld_urls", scoped)
    monkeypatch.setattr(PageRecordingGate, "call_urls", down)

    text = _served_eval_text(auth_client, queue, item, surface)

    assert raised
    _assert_eval_text(text, False)
    # The item's own content is served withheld, not as an unresolved item:
    # without the except, the lookup error leaves the gate and the content
    # reader answers with its error stub instead.
    raised.clear()
    source = _text(_export(auth_client, queue))
    assert raised
    assert "Could not resolve content" not in source
    _assert_withheld(source)
