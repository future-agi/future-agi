"""Recording URLs of simulation calls on the tracer detail read paths.

A span pulled from a voice provider is linked to its simulation call by the
``fi.simulator.call_execution_id`` span attribute. Where the environment that
owns the call's run keeps no recordings, the span detail (both its branches),
the voice-call detail and the trace detail serve none of the span's recording
URLs: the recording attributes, the raw provider payload's recordings and the
same URL under any other key are left out, and everything else is served as
before. A run kept at a level that keeps recordings, a run no environment
owns, and a span that names no call id (no link, or a link that is not a
call id) are unchanged. A span whose call id names no call of the caller's
organization is withheld, with no URL at all: the link cannot be checked.
The voice-call detail also withholds a call linked in the span metadata only,
and serves a withheld call with no URL at all, also where the organization is
known. The span detail (both its branches) withholds a span whose trace's
Postgres trace row alone links the call, in its own metadata. A page asks
for the levels at most twice, however many rows it has; each lookup runs in
a savepoint of its own, counted with it.

Every surface reads a span's link with the one shared resolver, so a call
linked only in the span metadata, the raw provider log or the eval
attributes is withheld on the span and trace detail too, and one link that
names no call does not hide another that does. The trace detail also asks
the run or call the request names, which can only withhold more. A withheld
span loses its linked call's own recording URLs (and its rerun snapshots')
under any key, read once per page. The trace detail's Postgres trace row is
withheld with its spans. A span that names a call where the organization is
unknown is withheld, with no URL at all. Two spellings of one call id are
one call, and every surface reads one provider call id. The eval
playground's session mapping asks once per trace, not once per call, and
reads the span metadata too, on the ClickHouse read source as on Postgres;
there it reads every span with its attributes_extra, where a raw provider log
held as an object and the eval attributes are kept, while a read with no gate
stays lean. A trace is gated as a whole, as the trace detail gates it: a child
span that links no call itself is withheld on the span detail and in the
session mapping where another span of its trace links a withheld call, and
the session mapping reads the session's traces and each trace once however
many paths walk them. The span detail by reference reads the span's trace,
its link-bearing columns only, within the trace detail's bound, and a trace
over it is not served only where the span or a span read names a call or a
simulation mark or the organization has a call (a provider call id alone
counts only then). The span list gates a child span by every span of
its trace, read once for the page within that bound, their metadata
included, under the read's own result row limit; a trace over it is served
with no URL only where the page or the organization may hold a call. A
withheld span carries no attachment reference either, on the trace detail,
the voice-call detail and the voice-call list: neither the references
attribute nor a reference in message content. A span served as it is read
keeps them.

The ClickHouse reads are stood in for; the list surfaces, which need the real
store, are in ``test_simulation_call_recordings_lists``.
"""

import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from rest_framework import status

from model_hub.tests.test_eval_playground_call_recording_gate import (
    NO_RECORDING_LEVELS,
    RECORDING_LEVELS,
    RECORDING_URL,
    STEREO_URL,
)
from simulate.tests.test_call_recording_read_paths import _own, _voice_run
from tracer.services.clickhouse.v2.trace_detail_reads import TraceDetailRead
from tracer.services.simulation_recordings import (
    PageRecordingGate,
    span_call_links,
    span_provider_call_id,
    voice_call_links,
)
from tracer.services.simulation_visibility import (
    RESOURCE_MARK_KEY,
    SIMULATION_MARK_KEY,
)

pytestmark = pytest.mark.django_db

KEPT_LEVELS = (None, *RECORDING_LEVELS)
PROVIDER_URL = "https://recordings.example.test/provider-raw.wav"
ALL_URLS = (RECORDING_URL, STEREO_URL, PROVIDER_URL)
# A recording URL held under a key that names no recording.
OTHER_KEY = "gen_ai.audio.url"
SPAN_START = datetime(2026, 8, 8, 12, 20, tzinfo=UTC)


def linked_attributes(call_id):
    """A pulled voice call's attributes, linked to ``call_id`` when given."""
    attributes = {
        "conversation.recording.mono.combined": RECORDING_URL,
        "conversation.recording.stereo": STEREO_URL,
        "recording_url": RECORDING_URL,
        OTHER_KEY: RECORDING_URL,
        "raw_log": json.dumps(
            {
                "recordingUrl": PROVIDER_URL,
                "stereoRecordingUrl": STEREO_URL,
                "endedReason": "customer-ended-call",
            }
        ),
        "call.status": "ended",
        "recording_enabled": "true",
    }
    if call_id is not None:
        attributes[SIMULATION_MARK_KEY] = str(call_id)
    return attributes


def assert_no_recording(payload):
    served = json.dumps(payload, default=str)
    for url in ALL_URLS:
        assert url not in served


def assert_unchanged(attributes):
    assert attributes["conversation.recording.stereo"] == STEREO_URL
    assert attributes["recording_url"] == RECORDING_URL
    assert attributes[OTHER_KEY] == RECORDING_URL
    assert PROVIDER_URL in attributes["raw_log"]


# The attachment references a span carries as ingestion keeps them: the
# normalised references attribute, and a reference in message content.
ATTACHMENT_ID = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
OCCURRENCE_ID = "6f1d3c2a-8b4e-4f7a-9c0d-1e2f3a4b5c6d"
ATTACHMENT_REFS = json.dumps(
    [
        {
            "attachment_id": ATTACHMENT_ID,
            "direction": "output",
            "mime_type": "audio/wav",
            "modality": "audio",
            "occurrence_id": OCCURRENCE_ID,
            "purpose": "turn_recording",
        }
    ],
    separators=(",", ":"),
    sort_keys=True,
)
CONTENT_KEY = "llm.output_messages.0.message.contents.0.message_content.audio"
CONTENT_REF = f"fi-attachment:{OCCURRENCE_ID}"


def with_attachment_references(attributes):
    """``attributes`` with the attachment references of a span."""
    return {
        **attributes,
        "fi.attachment.schema_version": "1",
        "fi.attachment.refs": ATTACHMENT_REFS,
        CONTENT_KEY: CONTENT_REF,
    }


def assert_no_attachment_reference(payload):
    served = json.dumps(payload, default=str).lower()
    assert "fi.attachment." not in served
    assert "fi-attachment:" not in served
    assert ATTACHMENT_ID not in served
    assert OCCURRENCE_ID not in served


def assert_attachment_references(payload):
    served = json.dumps(payload, default=str)
    assert "fi.attachment.refs" in served
    assert ATTACHMENT_ID in served
    assert CONTENT_REF in served


def linked_call(organization, workspace, level):
    run_test, _, (call,) = _voice_run(organization, workspace)
    _own(run_test, level, organization, workspace)
    return call


@pytest.fixture
def other_org_call(user):
    from accounts.models.organization import Organization
    from accounts.models.workspace import Workspace

    suffix = uuid.uuid4().hex[:8]
    other_org = Organization.objects.create(name=f"Other Org {suffix}")
    other_workspace = Workspace.objects.create(
        name=f"Other Workspace {suffix}",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    return linked_call(other_org, other_workspace, "traces")


@pytest.fixture
def unlinked_id(organization, workspace, other_org_call):
    """The link of a span that links no call of the caller's organization."""

    def make(kind):
        return {
            "none": None,
            "random": uuid.uuid4(),
            "not-a-call-id": "not-a-call-id",
            "other-org": other_org_call.id,
        }[kind]

    return make


# Links that name no call id: the span is served as it is.
UNLINKED = ("none", "not-a-call-id")
# Call ids that name no call of the caller's organization: the link cannot be
# checked, so the span is served without recordings and with no URL at all.
UNRESOLVED = ("random", "other-org")


def span_row(project, attributes, *, span_id=None, trace_id=None, parent=None):
    return {
        "id": span_id or uuid.uuid4().hex[:16],
        "project_id": str(project.id),
        "project_version_id": None,
        "trace_id": trace_id or str(uuid.uuid4()),
        "parent_span_id": parent or "",
        "name": "conversation",
        "observation_type": "conversation",
        "start_time": SPAN_START,
        "end_time": SPAN_START + timedelta(seconds=30),
        "latency_ms": 30_000,
        "input": None,
        "output": None,
        "model": None,
        "model_parameters": None,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "cost": 0.0,
        "status": "OK",
        "status_message": None,
        "tags": "[]",
        "metadata_json": "{}",
        "span_events": "[]",
        "provider": "vapi",
        "custom_eval_config_id": None,
        "span_attributes": "{}",
        "attrs_string": attributes,
        "attrs_number": {},
        "attrs_bool": {},
        # The physical identity the reference read returns.
        "start_hour": SPAN_START.replace(minute=0),
        "service_name": "voice",
        "_version": "2",
        "is_deleted": 0,
        "resource_attrs": "{}",
    }


# --- Span detail ----------------------------------------------------------------


@pytest.fixture
def span_detail(auth_client, observe_project, monkeypatch):
    """GET the span detail of a span with ``attributes``, through the bare
    branch or the physical-reference branch, with a Postgres trace row of
    its trace holding ``trace_row`` when given."""
    from tracer.models.trace import Trace
    from tracer.services.clickhouse.v2 import trace_detail_reads
    from tracer.views import observation_span as views

    monkeypatch.setattr(views, "V2AnalyticsQueryService", lambda: object())

    def get(
        attributes,
        branch="bare",
        metadata=None,
        root_attributes=None,
        expected=status.HTTP_200_OK,
        other_spans=0,
        trace_row=None,
    ):
        row = span_row(observe_project, attributes)
        if metadata is not None:
            row["metadata_json"] = json.dumps(metadata)
        if trace_row is not None:
            Trace.objects.create(
                id=row["trace_id"], project=observe_project, name="call", **trace_row
            )
        # The span's trace: the span alone, or under a root span holding
        # ``root_attributes``, and ``other_spans`` more spans of the trace in
        # the trace store, which hold nothing. The bare branch reads the whole
        # trace; the physical branch reads the trace's spans from the trace
        # store.
        trace_rows = [row]
        trace_store_rows = [
            ch_span(row["trace_id"], row["project_id"], attributes, "{}")
        ]
        if root_attributes is not None:
            root = span_row(
                observe_project,
                root_attributes,
                span_id="root",
                trace_id=row["trace_id"],
            )
            row["parent_span_id"] = "root"
            trace_rows.insert(0, root)
            trace_store_rows.append(
                ch_span(row["trace_id"], root["project_id"], root_attributes, "{}")
            )
        trace_store_rows.extend(
            ch_span(row["trace_id"], row["project_id"], {}, "{}")
            for _ in range(other_spans)
        )
        monkeypatch.setattr(
            "tracer.services.clickhouse.v2.get_reader",
            _trace_reader(trace_store_rows, trace_store_rows, []),
        )
        if branch == "bare":
            monkeypatch.setattr(
                trace_detail_reads,
                "read_span_detail",
                lambda **_: SimpleNamespace(spans=trace_rows, evals=[]),
            )
            query = {}
        else:
            monkeypatch.setattr(views, "read_physical_span_detail", lambda **_: row)
            query = {
                "project_id": str(observe_project.id),
                "trace_id": row["trace_id"],
                "start_hour": row["start_hour"].isoformat(),
                "observation_type": row["observation_type"],
                "service_name": row["service_name"],
                "expected_start_time": row["start_time"].isoformat(),
                "expected_version": row["_version"],
            }
        response = auth_client.get(f"/tracer/observation-span/{row['id']}/", query)
        assert response.status_code == expected, response.data
        if expected != status.HTTP_200_OK:
            return response.data
        return response.data["result"]["observation_span"]

    return get


@pytest.mark.parametrize("branch", ["bare", "physical"])
@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_span_detail_serves_no_recording_of_a_linked_call_where_none_is_kept(
    span_detail, organization, workspace, level, branch
):
    call = linked_call(organization, workspace, level)

    span = span_detail(linked_attributes(call.id), branch)

    assert_no_recording(span)
    attributes = span["span_attributes"]
    assert attributes["call.status"] == "ended"
    assert attributes["recording_enabled"] == "true"
    assert "customer-ended-call" in attributes["raw_log"]
    assert "recording_url" not in span
    assert "stereo_recording_url" not in span


@pytest.mark.parametrize("branch", ["bare", "physical"])
@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_span_detail_keeps_the_recording_where_kept(
    span_detail, organization, workspace, level, branch
):
    call = linked_call(organization, workspace, level)

    span = span_detail(linked_attributes(call.id), branch)

    assert_unchanged(span["span_attributes"])
    if branch == "physical":
        # Only the physical branch lifts a voice span's recording to the top.
        assert span["recording_url"] == RECORDING_URL


@pytest.mark.parametrize("branch", ["bare", "physical"])
@pytest.mark.parametrize("link", UNLINKED)
def test_span_detail_leaves_a_span_that_names_no_call_id(
    span_detail, unlinked_id, branch, link
):
    span = span_detail(linked_attributes(unlinked_id(link)), branch)

    assert_unchanged(span["span_attributes"])


@pytest.mark.parametrize("branch", ["bare", "physical"])
@pytest.mark.parametrize("link", UNRESOLVED)
def test_span_detail_withholds_a_call_id_that_names_no_call_of_the_organization(
    span_detail, unlinked_id, branch, link
):
    span = span_detail(linked_attributes(unlinked_id(link)), branch)

    assert_no_recording(span)
    _assert_no_url(span["span_attributes"])
    assert span["span_attributes"]["call.status"] == "ended"
    assert "customer-ended-call" in span["span_attributes"]["raw_log"]


def _row_linking(call_id):
    """A Postgres trace row whose own metadata alone links ``call_id``."""
    return {"metadata": {"call_execution_id": str(call_id), "note": "kept"}}


@pytest.mark.parametrize("branch", ["bare", "physical"])
@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_span_detail_withholds_a_span_whose_trace_row_alone_links_the_call(
    span_detail, organization, workspace, level, branch
):
    withheld = linked_call(organization, workspace, level)
    kept = linked_call(organization, workspace, "full")

    # The span links no call itself: only its trace's Postgres trace row does.
    span = span_detail(
        linked_attributes(None), branch, trace_row=_row_linking(withheld.id)
    )
    kept_span = span_detail(
        linked_attributes(None), branch, trace_row=_row_linking(kept.id)
    )

    assert_no_recording(span)
    _assert_no_url(span)
    attributes = span["span_attributes"]
    assert attributes["call.status"] == "ended"
    assert "customer-ended-call" in attributes["raw_log"]
    assert "recording_url" not in span
    assert "stereo_recording_url" not in span
    # A span of a run that keeps its recordings is served as it is read.
    assert_unchanged(kept_span["span_attributes"])
    if branch == "physical":
        assert kept_span["recording_url"] == RECORDING_URL


# A child span that links no call itself and holds a copy of its trace's
# recording, under a key that names none, as a TTS span does.
CHILD_ATTRIBUTES = {"tts.audio": RECORDING_URL, "tts.voice": "alloy"}


@pytest.mark.parametrize("branch", ["bare", "physical"])
@pytest.mark.parametrize("level", ["traces", "full"])
def test_span_detail_serves_a_child_span_as_its_trace_is_served(
    span_detail, organization, workspace, level, branch
):
    call = linked_call(organization, workspace, level)

    span = span_detail(
        dict(CHILD_ATTRIBUTES), branch, root_attributes=linked_attributes(call.id)
    )

    if level == "traces":
        assert span["span_attributes"] == {"tts.voice": "alloy"}
        assert_no_recording(span)
    else:
        assert span["span_attributes"] == CHILD_ATTRIBUTES


@pytest.mark.parametrize("level", ["traces", "full"])
def test_span_for_run_serves_a_child_span_as_its_trace_is_served(
    organization, workspace, level
):
    from model_hub.utils.eval_playground_span_context import span_for_run

    call = linked_call(organization, workspace, level)
    root = SimpleNamespace(span_attributes=linked_attributes(call.id), metadata={})
    child = {"id": "child", "span_attributes": dict(CHILD_ATTRIBUTES), "metadata": {}}

    served = span_for_run(child, organization, trace_spans=[root, child])

    # Alone, the child links nothing.
    assert span_for_run(child, organization) is child
    if level == "traces":
        assert served["span_attributes"] == {"tts.voice": "alloy"}
        assert served["id"] == "child"
    else:
        assert served is child


def test_a_withheld_trace_loses_the_recordings_its_spans_hold_in_their_metadata(
    organization, workspace
):
    """The span context and the session mapping leave out of a span of a
    withheld trace the recording URL another span of the trace holds only in
    its metadata column, copied under a key that names none."""
    from model_hub.utils.eval_playground_span_context import (
        _RunRecordingGate,
        span_for_run,
    )

    call = linked_call(organization, workspace, "traces")
    root_attributes = {SIMULATION_MARK_KEY: str(call.id), "call.status": "ended"}
    root_metadata = json.dumps({"recording_url": ROOT_ONLY_URL})
    child_attributes = {"tts.voice": "alloy", "notes": ROOT_ONLY_URL}
    root = {"span_attributes": root_attributes, "metadata": root_metadata}
    child = {"id": "child", "span_attributes": child_attributes, "metadata": "{}"}

    served = span_for_run(child, organization, trace_spans=[root, child])

    assert served["span_attributes"]["tts.voice"] == "alloy"
    assert ROOT_ONLY_URL not in json.dumps(served)

    gate = _RunRecordingGate(organization)
    gate.prime([root_attributes, child_attributes], [root_metadata, "{}"], ["t1", "t1"])
    mapped = gate(child_attributes, "{}", "t1")

    assert mapped["tts.voice"] == "alloy"
    assert ROOT_ONLY_URL not in json.dumps(mapped)


@pytest.mark.parametrize("cause", [None, "linked span", "organization has calls"])
def test_the_trace_read_for_a_span_is_bounded_as_the_trace_detail(
    organization, workspace, monkeypatch, cause
):
    """The span detail by physical reference and the playground's span context
    read the span's trace once, its link-bearing columns only, at most one
    span over the trace detail's bound. A trace over it is not taken for the
    whole trace where the span or a span read names a link, or the
    organization has any simulation call; elsewhere the spans read are
    returned."""
    from model_hub.utils.eval_playground_span_context import (
        TraceSpansUnavailable,
        trace_spans_for_run,
    )
    from tracer.services.clickhouse.v2 import trace_detail_reads
    from tracer.services.simulation_recordings import TRACE_LINK_COLUMNS

    bound = trace_detail_reads._MAX_PHYSICAL_SPANS
    trace = SimpleNamespace(id=str(uuid.uuid4()), project_id=str(uuid.uuid4()))
    rows = [ch_span(trace.id, trace.project_id, {}, "{}") for _ in range(bound + 1)]
    span = {"span_attributes": dict(CHILD_ATTRIBUTES), "metadata": {}}
    if cause == "linked span":
        # The link names no call of the organization, which has none.
        span["span_attributes"][SIMULATION_MARK_KEY] = str(uuid.uuid4())
    elif cause == "organization has calls":
        linked_call(organization, workspace, "full")
    calls = []
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_reader", _trace_reader(rows, rows, calls)
    )

    def read():
        return trace_spans_for_run(trace.id, trace.project_id, organization, span=span)

    if cause is None:
        assert len(read()) == bound + 1
    else:
        with pytest.raises(TraceSpansUnavailable):
            read()
    # One read, of the link-bearing columns, of one span more than the bound.
    assert calls == [
        ("trace_spans", (trace.id,), trace.project_id, TRACE_LINK_COLUMNS, bound + 1)
    ]


@pytest.mark.parametrize("cause", [None, "linked span", "organization has calls"])
def test_a_trace_read_that_finds_no_span_is_not_taken_for_the_whole_trace(
    organization, workspace, monkeypatch, cause
):
    """A trace read that finds no span of the trace, not even the span
    served, did not read it whole either: as a trace over the bound, it is
    not taken for the whole trace where the span names a link or the
    organization has any simulation call; elsewhere no span is returned."""
    from model_hub.utils.eval_playground_span_context import (
        TraceSpansUnavailable,
        trace_spans_for_run,
    )

    trace = SimpleNamespace(id=str(uuid.uuid4()), project_id=str(uuid.uuid4()))
    span = {"span_attributes": dict(CHILD_ATTRIBUTES), "metadata": {}}
    if cause == "linked span":
        # The link names no call of the organization, which has none.
        span["span_attributes"][SIMULATION_MARK_KEY] = str(uuid.uuid4())
    elif cause == "organization has calls":
        linked_call(organization, workspace, "full")
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_reader", _trace_reader([], [], [])
    )

    def read():
        return trace_spans_for_run(trace.id, trace.project_id, organization, span=span)

    if cause is None:
        assert read() == []
    else:
        with pytest.raises(TraceSpansUnavailable):
            read()


@pytest.mark.parametrize("cause", ["linked root", "organization has calls"])
def test_span_detail_by_reference_is_not_served_where_its_trace_is_over_the_bound(
    span_detail, organization, workspace, cause
):
    """A trace of more than the trace detail's bound of spans, in an
    organization with simulation calls, is not read whole: the span is not
    served, whether or not a span read links a call."""
    from tracer.services.clickhouse.v2 import trace_detail_reads

    call = linked_call(organization, workspace, "traces")
    root = (
        linked_attributes(call.id)
        if cause == "linked root"
        else {"call.status": "ended"}
    )

    data = span_detail(
        dict(CHILD_ATTRIBUTES),
        "physical",
        root_attributes=root,
        expected=status.HTTP_503_SERVICE_UNAVAILABLE,
        # The span, its root and as many more: one span over the bound read.
        other_spans=trace_detail_reads._MAX_PHYSICAL_SPANS,
    )

    assert "span_reference_unavailable" in json.dumps(data, default=str)
    assert_no_recording(data)


def test_span_detail_by_reference_serves_an_ordinary_trace_over_the_bound(
    span_detail, organization
):
    """In an organization with no simulation call, where neither the span nor
    a span read names a link, a span of a trace of more than the trace
    detail's bound of spans is served as it was."""
    from simulate.models.test_execution import CallExecution
    from tracer.services.clickhouse.v2 import trace_detail_reads

    assert not CallExecution._base_manager.filter(
        test_execution__run_test__organization=organization
    ).exists()

    span = span_detail(
        dict(CHILD_ATTRIBUTES),
        "physical",
        root_attributes={"call.status": "ended"},
        other_spans=trace_detail_reads._MAX_PHYSICAL_SPANS,
    )

    assert span["span_attributes"] == CHILD_ATTRIBUTES


# A provider call id in the raw provider log: every pulled voice call holds
# one, production calls included.
PROVIDER_CALL_ID = "provider-call-0001"
# A call link that is not a simulation mark.
LINK_ONLY_KEY = "call_execution_id"


def provider_attributes():
    """A pulled voice call's attributes whose raw provider log names its
    provider call id, with no call link and no simulation mark."""
    attributes = linked_attributes(None)
    raw_log = json.loads(attributes["raw_log"])
    attributes["raw_log"] = json.dumps({**raw_log, "id": PROVIDER_CALL_ID})
    return attributes


@pytest.mark.parametrize("calls", [False, True])
def test_span_detail_by_reference_over_the_bound_with_a_provider_call_id_only(
    span_detail, organization, workspace, calls
):
    """Every call lookup is scoped to the organization, so a provider call id
    names a call only where the organization has one. In an organization
    with no simulation call, a span of a trace over the bound whose span and
    spans read carry only a provider call id is served, its recordings
    included; where the organization has a call, it is not served."""
    from tracer.services.clickhouse.v2 import trace_detail_reads

    if calls:
        linked_call(organization, workspace, "full")
    expected = status.HTTP_503_SERVICE_UNAVAILABLE if calls else status.HTTP_200_OK

    result = span_detail(
        provider_attributes(),
        "physical",
        root_attributes=provider_attributes(),
        expected=expected,
        other_spans=trace_detail_reads._MAX_PHYSICAL_SPANS,
    )

    if calls:
        assert "span_reference_unavailable" in json.dumps(result, default=str)
        assert_no_recording(result)
    else:
        assert result["provider_call_id"] == PROVIDER_CALL_ID
        assert_unchanged(result["span_attributes"])


@pytest.mark.parametrize("key", [LINK_ONLY_KEY, RESOURCE_MARK_KEY])
def test_span_detail_by_reference_over_the_bound_with_a_link_and_no_call(
    span_detail, organization, key
):
    """A call link or a simulation mark on a span read still keeps a span of a
    trace over the bound from being served where the organization has no
    simulation call."""
    from tracer.services.clickhouse.v2 import trace_detail_reads

    value = str(uuid.uuid4()) if key == LINK_ONLY_KEY else "simulation"

    data = span_detail(
        provider_attributes(),
        "physical",
        root_attributes={"call.status": "ended", key: value},
        expected=status.HTTP_503_SERVICE_UNAVAILABLE,
        other_spans=trace_detail_reads._MAX_PHYSICAL_SPANS,
    )

    assert "span_reference_unavailable" in json.dumps(data, default=str)
    assert_no_recording(data)


@pytest.mark.parametrize("holder", ["span context", "spans read"])
@pytest.mark.parametrize("calls", [False, True])
def test_the_playground_span_context_over_the_bound_with_a_provider_call_id_only(
    organization, workspace, holder, calls
):
    """The playground's span context of a trace over the bound, where only a
    provider call id is named: by the span context alone (lifted from
    ``vapi.call_id``, which the link resolver does not read) or by the spans
    read. Handed over in an organization with no simulation call, its
    recordings included; not handed over where the organization has one."""
    from model_hub.utils.eval_playground_span_context import (
        TraceSpansUnavailable,
        build_span_context,
        read_trace_spans,
        span_for_run,
    )
    from tracer.services.clickhouse.v2 import trace_detail_reads

    if calls:
        linked_call(organization, workspace, "full")
    bound = trace_detail_reads._MAX_PHYSICAL_SPANS
    trace = SimpleNamespace(id=str(uuid.uuid4()), project_id=str(uuid.uuid4()))
    read_attributes = provider_attributes() if holder == "spans read" else {}
    rows = [
        ch_span(trace.id, trace.project_id, read_attributes, "{}")
        for _ in range(bound + 1)
    ]
    attributes = {"vapi.call_id": PROVIDER_CALL_ID, "recording_url": RECORDING_URL}
    context = build_span_context(
        SimpleNamespace(
            id="span-1",
            trace_id=trace.id,
            name="conversation",
            observation_type="conversation",
            input=None,
            output=None,
            span_attributes=attributes,
            resource_attributes={},
            status="OK",
            status_message=None,
            model=None,
            provider="vapi",
            start_time=None,
            end_time=None,
            latency_ms=None,
            cost=None,
            prompt_tokens=0,
            completion_tokens=0,
            total_tokens=0,
            metadata={},
            tags=[],
        )
    )
    assert context["provider_call_id"] == PROVIDER_CALL_ID
    reader = _trace_reader(rows, rows, [])()
    memo: dict = {}

    def read():
        return read_trace_spans(
            reader, trace.id, trace.project_id, organization, span=context, memo=memo
        )

    if calls:
        with pytest.raises(TraceSpansUnavailable):
            read()
        return
    trace_spans = read()
    assert len(trace_spans) == bound + 1
    served = span_for_run(context, organization, memo, trace_spans=trace_spans)
    assert served["recording_url"] == RECORDING_URL
    assert served["span_attributes"] == attributes


# --- Span list, gated by trace --------------------------------------------------


# A recording URL only the trace's root holds under a key that names one.
ROOT_ONLY_URL = "https://recordings.example.test/root-only-stereo.wav"


@pytest.mark.parametrize("level", ["traces", "full"])
@pytest.mark.parametrize(
    "holder", ["root on the page", "root off the page", "child off the page"]
)
def test_the_span_list_gate_serves_a_child_span_as_its_trace_is_served(
    organization, workspace, level, holder
):
    """A child span that links no call itself is served as its trace is:
    decided by every span of its trace read for the page, whichever span
    holds the link and whether or not it is on the page."""
    from tracer.services.simulation_recordings import TracePageRecordingGate

    call = linked_call(organization, workspace, level)
    trace = (str(uuid.uuid4()), str(uuid.uuid4()))
    child = dict(CHILD_ATTRIBUTES)
    if holder == "child off the page":
        root_attributes = linked_attributes(None)
        trace_spans = [
            (root_attributes, "{}"),
            ({SIMULATION_MARK_KEY: str(call.id)}, "{}"),
            (child, "{}"),
        ]
    else:
        root_attributes = linked_attributes(call.id)
        trace_spans = [(root_attributes, "{}"), (child, "{}")]
    rows = [root_attributes, child] if holder == "root on the page" else [child]
    gate = TracePageRecordingGate(
        organization, rows, [trace] * len(rows), trace_spans={trace: trace_spans}
    )
    served = gate.attributes(child, trace)
    entry = gate.payload({"span_id": "child", "output": RECORDING_URL}, child, trace)

    if level == "traces":
        assert gate.withholds_trace(trace)
        assert served == {"tts.voice": "alloy"}
        assert_no_recording(entry)
    else:
        assert not gate.withholds_trace(trace)
        assert served == CHILD_ATTRIBUTES
        assert entry["output"] == RECORDING_URL


def test_the_span_list_gate_cuts_the_root_urls_from_a_trace_a_row_withholds(
    organization, workspace
):
    """A trace a page row already withholds is served without the recording
    URLs of every span of it read, its root off the page included: a URL only
    the root holds, copied under a key that names none on a row, is cut."""
    from tracer.services.simulation_recordings import TracePageRecordingGate

    call = linked_call(organization, workspace, "traces")
    trace = (str(uuid.uuid4()), str(uuid.uuid4()))
    root = {"conversation.recording.stereo": ROOT_ONLY_URL, "call.status": "ended"}
    row = {SIMULATION_MARK_KEY: str(call.id), OTHER_KEY: ROOT_ONLY_URL}
    child = {"tts.voice": "alloy", "notes": ROOT_ONLY_URL}
    gate = TracePageRecordingGate(
        organization,
        [row, child],
        [trace, trace],
        trace_spans={trace: [(root, "{}"), (row, "{}"), (child, "{}")]},
    )

    assert gate.withholds_trace(trace)
    assert OTHER_KEY not in gate.attributes(row, trace)
    assert ROOT_ONLY_URL not in json.dumps(gate.attributes(child, trace))
    entry = gate.payload({"span_id": "child", "output": ROOT_ONLY_URL}, child, trace)
    assert ROOT_ONLY_URL not in json.dumps(entry)


def test_the_span_list_gate_cuts_the_root_metadata_urls_from_a_withheld_trace(
    organization, workspace
):
    """A recording URL a span read for the page holds only in its metadata
    column is cut from the rows of its withheld trace too, copied under a key
    that names none on a row."""
    from tracer.services.simulation_recordings import TracePageRecordingGate

    call = linked_call(organization, workspace, "traces")
    trace = (str(uuid.uuid4()), str(uuid.uuid4()))
    root = {"call.status": "ended"}
    root_metadata = json.dumps({"recording_url": ROOT_ONLY_URL})
    row = {SIMULATION_MARK_KEY: str(call.id), "call.status": "ended"}
    child = {"tts.voice": "alloy", "notes": ROOT_ONLY_URL}
    gate = TracePageRecordingGate(
        organization,
        [row, child],
        [trace, trace],
        trace_spans={trace: [(root, root_metadata), (row, "{}"), (child, "{}")]},
    )

    assert gate.withholds_trace(trace)
    assert ROOT_ONLY_URL not in json.dumps(gate.attributes(child, trace))
    entry = gate.payload({"span_id": "child", "output": ROOT_ONLY_URL}, child, trace)
    assert ROOT_ONLY_URL not in json.dumps(entry)


def _over_bound_gate(organization, spans_read):
    """A page of one child span in each of three traces: one read with more
    spans than the bound (``spans_read`` and the child), one read whole, and
    one the read found no span of."""
    from tracer.services.simulation_recordings import TracePageRecordingGate

    big = (str(uuid.uuid4()), str(uuid.uuid4()))
    small = (big[0], str(uuid.uuid4()))
    unread = (big[0], str(uuid.uuid4()))
    child = {**CHILD_ATTRIBUTES, "notes": "see https://example.test/page"}
    gate = TracePageRecordingGate(
        organization,
        [child, child, child],
        [big, small, unread],
        trace_spans={
            big: [(attributes, "{}") for attributes in spans_read] + [(child, "{}")],
            small: [(child, "{}")],
        },
    )
    return gate, child, big, small, unread


@pytest.mark.parametrize(
    "cause", ["linked span", "call link", "simulation mark", "organization has calls"]
)
def test_the_span_list_gate_withholds_a_trace_over_the_bound(
    organization, workspace, monkeypatch, cause
):
    """A trace read with more spans than the trace detail's bound was not
    read whole, nor was a trace of which the read found no span. Where a span
    read links a call or holds a simulation mark, or the organization has any
    call, their rows are served without recordings and with no URL at all,
    though no span read links a withheld call. Other traces are unchanged."""
    from tracer.services.clickhouse.v2 import trace_detail_reads

    monkeypatch.setattr(trace_detail_reads, "_MAX_PHYSICAL_SPANS", 1)
    if cause == "linked span":
        # The link names no call of the organization, which has none.
        spans_read = [{SIMULATION_MARK_KEY: str(uuid.uuid4())}]
    elif cause == "call link":
        # A link only, beside a provider call id, in an organization with none.
        spans_read = [{**provider_attributes(), LINK_ONLY_KEY: str(uuid.uuid4())}]
    elif cause == "simulation mark":
        # A mark only, naming no call, beside a provider call id.
        spans_read = [{**provider_attributes(), RESOURCE_MARK_KEY: "simulation"}]
    else:
        linked_call(organization, workspace, "full")
        spans_read = [{}]
    gate, child, big, small, unread = _over_bound_gate(organization, spans_read)

    assert gate.withholds_trace(big)
    assert gate.withholds_trace(unread)
    assert not gate.withholds_trace(small)
    assert "https://" not in json.dumps(gate.attributes(child, big))
    assert "https://" not in json.dumps(gate.attributes(child, unread))
    assert gate.attributes(child, small) == child


def test_the_span_list_gate_serves_an_ordinary_trace_over_the_bound(
    organization, monkeypatch, django_assert_num_queries
):
    """Where no row or span read names a call, a provider call id or a
    simulation mark, and the organization has no call, a trace not read whole
    is served as any other trace is, its URLs included: one query asks the
    organization for a call, in a savepoint of its own (SAVEPOINT and
    RELEASE SAVEPOINT are counted too)."""
    from tracer.services.clickhouse.v2 import trace_detail_reads

    monkeypatch.setattr(trace_detail_reads, "_MAX_PHYSICAL_SPANS", 1)
    with django_assert_num_queries(3):
        gate, child, big, small, unread = _over_bound_gate(organization, [{}])

    for trace in (big, small, unread):
        assert not gate.withholds_trace(trace)
        assert gate.attributes(child, trace) == child
        entry = gate.payload({"output": RECORDING_URL}, child, trace)
        assert entry["output"] == RECORDING_URL


@pytest.mark.parametrize("calls", [False, True])
def test_the_span_list_gate_over_the_bound_with_a_provider_call_id_only(
    organization, workspace, monkeypatch, calls
):
    """Where the page's row and the spans read carry only a provider call id,
    a trace not read whole is served with its URLs in an organization with no
    simulation call, and with no URL at all where the organization has one."""
    from tracer.services.clickhouse.v2 import trace_detail_reads
    from tracer.services.simulation_recordings import TracePageRecordingGate

    monkeypatch.setattr(trace_detail_reads, "_MAX_PHYSICAL_SPANS", 1)
    if calls:
        linked_call(organization, workspace, "full")
    trace = (str(uuid.uuid4()), str(uuid.uuid4()))
    row = provider_attributes()
    gate = TracePageRecordingGate(
        organization,
        [row],
        [trace],
        trace_spans={trace: [(provider_attributes(), "{}"), (row, "{}")]},
    )

    if calls:
        assert gate.withholds_trace(trace)
        assert "https://" not in json.dumps(gate.attributes(row, trace))
    else:
        assert not gate.withholds_trace(trace)
        assert gate.attributes(row, trace) == row
        entry = gate.payload({"output": RECORDING_URL}, row, trace)
        assert entry["output"] == RECORDING_URL


def test_the_span_list_reads_every_span_of_its_traces_once_per_project():
    """Every span of the page's traces is read in one statement per project
    of the page, on the caller's executor, its link-bearing columns only,
    attributes_extra included, within the trace detail's bound."""
    from tracer.services.clickhouse.v2 import trace_detail_reads
    from tracer.services.simulation_recordings import trace_link_spans

    calls = []
    extra = json.dumps({"raw_log": {"call_execution_id": "abc"}})

    def execute(sql, params, settings):
        calls.append((sql, params, settings))
        return [
            {
                "trace_id": trace_id,
                "attrs_string": {"call.status": "ended", "span": str(index)},
                "attrs_number": {},
                "attrs_bool": {},
                "attributes_extra": extra,
                "metadata": '{"call_execution_id": "def"}',
            }
            for trace_id in params["tids"]
            for index in range(2)
        ]

    spans = trace_link_spans(
        [("p1", "t1"), ("p1", "t2"), ("p2", "t1"), ("p1", "t1")], execute
    )

    assert [(params["tids"], params["pid"]) for _, params, _ in calls] == [
        (("t1", "t2"), "p1"),
        (("t1",), "p2"),
    ]
    sql, _, settings = calls[0]
    assert sql.startswith(
        "SELECT trace_id, attrs_string, attrs_number, attrs_bool, attributes_extra, "
        "toJSONString(metadata) AS metadata FROM spans FINAL "
    )
    bound = trace_detail_reads._MAX_PHYSICAL_SPANS + 1
    assert sql.endswith(f"LIMIT {bound} BY trace_id")
    # Its own result row limit: the bound for each of its two traces.
    assert settings == {"use_skip_indexes_if_final": 1, "max_result_rows": 2 * bound}
    assert calls[1][2]["max_result_rows"] == bound
    assert set(spans) == {("p1", "t1"), ("p1", "t2"), ("p2", "t1")}
    [(first, metadata), (second, _)] = spans[("p2", "t1")]
    assert (first["span"], second["span"]) == ("0", "1")
    assert first["raw_log"] == {"call_execution_id": "abc"}
    assert metadata == '{"call_execution_id": "def"}'


def test_the_reader_reads_the_spans_of_a_trace_under_their_own_row_limit():
    """The span detail by physical reference and the playground's span context
    run the span list's trace read on the trace store's reader: its
    link-bearing columns only, by name, with its own result row limit."""
    from tracer.services.clickhouse.v2.span_reader import CHSpanReader
    from tracer.services.simulation_recordings import TRACE_LINK_COLUMNS

    sent = []

    class Client:
        def query(self, sql, parameters=None, settings=None):
            sent.append((sql, parameters, settings))
            row = ("t1", {"call.status": "ended"}, {}, {}, "{}", '{"a": 1}')
            return SimpleNamespace(result_rows=[row])

    reader = CHSpanReader.__new__(CHSpanReader)
    reader._client = Client()

    rows = reader.trace_spans(
        ["t1"], project_id="p1", columns=list(TRACE_LINK_COLUMNS), per_trace_limit=7
    )

    assert rows == [
        {
            "trace_id": "t1",
            "attrs_string": {"call.status": "ended"},
            "attrs_number": {},
            "attrs_bool": {},
            "attributes_extra": "{}",
            "metadata": '{"a": 1}',
        }
    ]
    [(sql, params, settings)] = sent
    assert sql.endswith("LIMIT 7 BY trace_id")
    assert params == {"tids": ("t1",), "pid": "p1"}
    assert settings == {"use_skip_indexes_if_final": 1, "max_result_rows": 7}


# --- Voice-call detail ----------------------------------------------------------


@pytest.fixture
def voice_detail(auth_client, observe_project, monkeypatch):
    """GET the voice-call detail of a call whose root span has ``attributes``
    and one child span that repeats its recording."""
    monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", lambda: object())
    monkeypatch.setattr(
        "tracer.views.trace.ObservabilityService.process_raw_logs",
        lambda *_args, **_kwargs: {
            "call_id": "provider-call",
            "recording_url": RECORDING_URL,
            "stereo_recording_url": STEREO_URL,
            "ended_reason": "customer-ended-call",
        },
    )

    def get(attributes, metadata=None):
        trace_id = str(uuid.uuid4())
        root = span_row(observe_project, attributes, span_id="root", trace_id=trace_id)
        if metadata is not None:
            root["metadata_json"] = json.dumps(metadata)
        child = span_row(
            observe_project,
            {"tts.audio": RECORDING_URL, "tts.voice": "alloy"},
            trace_id=trace_id,
            parent="root",
        )
        child["observation_type"] = "tts"
        detail = TraceDetailRead(
            project_id=str(observe_project.id),
            spans=(root, child),
            eval_config_ids=(),
            evals=(),
            annotations=(),
            query_count=3,
            elapsed_ms=1.0,
        )
        monkeypatch.setattr(
            "tracer.views.trace.read_trace_detail", lambda **_kwargs: detail
        )
        response = auth_client.get(
            "/tracer/trace/voice_call_detail/", {"trace_id": trace_id}
        )
        assert response.status_code == status.HTTP_200_OK, response.data
        return response.data["result"]

    return get


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_voice_detail_serves_no_recording_of_a_linked_call_where_none_is_kept(
    voice_detail, organization, workspace, level
):
    call = linked_call(organization, workspace, level)

    result = voice_detail(linked_attributes(call.id))

    assert_no_recording(result)
    assert result["recording"]["mono"]["combined_url"] is None
    assert result["recording"]["stereo_url"] is None
    assert result["recording_available"] is False
    assert result["recording_url"] is None
    assert result["stereo_recording_url"] is None
    assert result["ended_reason"] == "customer-ended-call"
    root, child = result["observation_span"]
    assert root["span_attributes"]["call.status"] == "ended"
    # The child span's copy of the recording, under a key that names none.
    assert child["span_attributes"] == {"tts.voice": "alloy"}


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_voice_detail_withholds_a_deleted_call_of_a_no_recording_run(
    voice_detail, organization, workspace, level
):
    from simulate.models.test_execution import CallExecution

    call = linked_call(organization, workspace, level)
    CallExecution._base_manager.filter(id=call.id).update(deleted=True)

    result = voice_detail(linked_attributes(call.id))

    assert_no_recording(result)


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_voice_detail_keeps_the_recording_where_kept(
    voice_detail, organization, workspace, level
):
    call = linked_call(organization, workspace, level)

    result = voice_detail(linked_attributes(call.id))

    assert result["recording"]["stereo_url"] == STEREO_URL
    assert result["recording_available"] is True
    assert result["recording_url"] == RECORDING_URL
    assert_unchanged(result["observation_span"][0]["span_attributes"])


@pytest.mark.parametrize("link", UNLINKED)
def test_voice_detail_leaves_a_call_that_names_no_call_id(
    voice_detail, unlinked_id, link
):
    result = voice_detail(linked_attributes(unlinked_id(link)))

    assert result["recording"]["stereo_url"] == STEREO_URL
    assert result["recording_url"] == RECORDING_URL


@pytest.mark.parametrize("link", UNRESOLVED)
def test_voice_detail_withholds_a_call_id_that_names_no_call_of_the_organization(
    voice_detail, unlinked_id, link
):
    result = voice_detail(linked_attributes(unlinked_id(link)))

    assert_no_recording(result)
    assert result["recording_available"] is False
    assert result["ended_reason"] == "customer-ended-call"
    root, child = result["observation_span"]
    assert root["span_attributes"]["call.status"] == "ended"
    assert child["span_attributes"] == {"tts.voice": "alloy"}


# Artifacts of a call the provider keeps that are not recordings.
PCAP_URL = "https://artifacts.example.test/call-capture.pcap"
LOG_URL = "https://artifacts.example.test/call-log.json"


def _with_call_artifacts(attributes):
    """``attributes`` whose raw provider log also holds the call's packet
    capture and log, under keys that name no recording."""
    raw_log = json.loads(attributes["raw_log"])
    raw_log["artifact"] = {"pcapUrl": PCAP_URL, "logUrl": LOG_URL}
    return {**attributes, "raw_log": json.dumps(raw_log)}


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_voice_detail_serves_a_withheld_call_with_no_url_at_all(
    voice_detail, organization, workspace, level
):
    # The organization is known and the link names a call of it: every URL
    # is left out all the same, the call's other artifacts included.
    withheld = linked_call(organization, workspace, level)
    kept = linked_call(organization, workspace, "full")

    result = voice_detail(_with_call_artifacts(linked_attributes(withheld.id)))
    kept_result = voice_detail(_with_call_artifacts(linked_attributes(kept.id)))

    _assert_no_url(result)
    for url in (PCAP_URL, LOG_URL):
        assert url not in json.dumps(result, default=str)
    assert result["recording_available"] is False
    assert result["ended_reason"] == "customer-ended-call"
    root, child = result["observation_span"]
    assert root["span_attributes"]["call.status"] == "ended"
    assert "customer-ended-call" in root["span_attributes"]["raw_log"]
    assert child["span_attributes"] == {"tts.voice": "alloy"}
    # A call of a run that keeps its recordings is served as it is read.
    kept_root = kept_result["observation_span"][0]
    assert_unchanged(kept_root["span_attributes"])
    kept_raw_log = json.loads(kept_root["span_attributes"]["raw_log"])
    assert kept_raw_log["artifact"] == {"pcapUrl": PCAP_URL, "logUrl": LOG_URL}
    assert kept_result["recording_url"] == RECORDING_URL
    assert kept_result["recording"]["stereo_url"] == STEREO_URL


def _metadata_link(form, call_id):
    """The span metadata linking ``call_id`` under the spelling ``form``."""
    return {
        "flat": {"fi.simulator.call_execution_id": str(call_id)},
        "camel": {"fi.simulator.callExecutionId": str(call_id)},
        "bare": {"call_execution_id": str(call_id)},
        "bare-camel": {"callExecutionId": str(call_id)},
        "nested": {"fi": {"simulator": {"call_execution_id": str(call_id)}}},
    }[form]


METADATA_LINK_FORMS = ("flat", "camel", "bare", "bare-camel", "nested")


@pytest.mark.parametrize("form", METADATA_LINK_FORMS)
@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_voice_detail_withholds_a_call_linked_in_the_span_metadata_only(
    voice_detail, organization, workspace, level, form
):
    call = linked_call(organization, workspace, level)
    attributes = linked_attributes(None)
    assert SIMULATION_MARK_KEY not in attributes

    result = voice_detail(attributes, metadata=_metadata_link(form, call.id))

    assert_no_recording(result)
    assert result["recording_available"] is False
    assert result["ended_reason"] == "customer-ended-call"


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_voice_detail_keeps_a_call_linked_in_the_span_metadata_where_kept(
    voice_detail, organization, workspace, level
):
    call = linked_call(organization, workspace, level)

    result = voice_detail(
        linked_attributes(None), metadata=_metadata_link("flat", call.id)
    )

    assert result["recording"]["stereo_url"] == STEREO_URL
    assert result["recording_url"] == RECORDING_URL


@pytest.mark.parametrize("form", METADATA_LINK_FORMS)
@pytest.mark.parametrize("encoding", ["object", "text", "quoted-text"])
def test_the_link_resolver_reads_one_link_from_the_span_metadata(form, encoding):
    # The one link resolver (``voice_call_links`` reads its first link) reads
    # the link from the span metadata, whichever way the metadata came back.
    call_id = str(uuid.uuid4())
    metadata = _metadata_link(form, call_id)
    if encoding != "object":
        metadata = json.dumps(metadata)
    if encoding == "quoted-text":
        metadata = json.dumps(metadata)

    link, provider_call_id = voice_call_links(
        span_attributes={"call.status": "ended"},
        eval_attributes={},
        raw_log={"id": "provider-call"},
        metadata=metadata,
        processed_log={},
    )

    assert link == call_id
    assert provider_call_id == "provider-call"
    # A link of the span's own attributes is read first.
    own = str(uuid.uuid4())
    assert voice_call_links(
        span_attributes={SIMULATION_MARK_KEY: own}, metadata=metadata
    ) == (own, None)


# --- Trace detail ---------------------------------------------------------------


@pytest.fixture
def trace_detail(auth_client, observe_project, monkeypatch):
    """GET the trace detail of a trace whose root span has ``attributes``,
    with a Postgres trace row holding ``trace_row`` when given."""
    from tracer.models.trace import Trace
    from tracer.services.clickhouse.v2 import trace_detail_reads

    monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", lambda: object())

    def get(attributes, metadata=None, query=None, trace_row=None):
        trace_id = str(uuid.uuid4())
        if trace_row is not None:
            Trace.objects.create(
                id=trace_id, project=observe_project, name="call", **trace_row
            )
        root = span_row(observe_project, attributes, span_id="root", trace_id=trace_id)
        if metadata is not None:
            root["metadata_json"] = json.dumps(metadata)
        child = span_row(
            observe_project,
            {"tts.audio": RECORDING_URL, "tts.voice": "alloy"},
            trace_id=trace_id,
            parent="root",
        )
        detail = TraceDetailRead(
            project_id=str(observe_project.id),
            spans=(root, child),
            eval_config_ids=(),
            evals=(),
            annotations=(),
            query_count=3,
            elapsed_ms=1.0,
        )
        monkeypatch.setattr(
            trace_detail_reads, "read_trace_detail", lambda **_kwargs: detail
        )
        response = auth_client.get(f"/tracer/trace/{trace_id}/", query or {})
        assert response.status_code == status.HTTP_200_OK, response.data
        return response.data["result"]

    return get


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_trace_detail_serves_no_recording_of_a_linked_call_where_none_is_kept(
    trace_detail, organization, workspace, level
):
    call = linked_call(organization, workspace, level)

    result = trace_detail(linked_attributes(call.id))

    assert_no_recording(result)
    assert "alloy" in json.dumps(result, default=str)
    assert "customer-ended-call" in json.dumps(result, default=str)


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_trace_detail_keeps_the_recording_where_kept(
    trace_detail, organization, workspace, level
):
    call = linked_call(organization, workspace, level)

    result = trace_detail(linked_attributes(call.id))

    served = json.dumps(result, default=str)
    for url in ALL_URLS:
        assert url in served


@pytest.mark.parametrize("link", UNLINKED)
def test_trace_detail_leaves_a_trace_that_names_no_call_id(
    trace_detail, unlinked_id, link
):
    result = trace_detail(linked_attributes(unlinked_id(link)))

    served = json.dumps(result, default=str)
    for url in ALL_URLS:
        assert url in served


@pytest.mark.parametrize("link", UNRESOLVED)
def test_trace_detail_withholds_a_call_id_that_names_no_call_of_the_organization(
    trace_detail, unlinked_id, link
):
    result = trace_detail(linked_attributes(unlinked_id(link)))

    assert_no_recording(result)
    served = json.dumps(result, default=str)
    assert "alloy" in served
    assert "customer-ended-call" in served


# --- Attachment references ------------------------------------------------------


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_trace_detail_serves_no_attachment_reference_of_a_withheld_trace(
    trace_detail, organization, workspace, level
):
    call = linked_call(organization, workspace, level)

    result = trace_detail(with_attachment_references(linked_attributes(call.id)))

    assert_no_attachment_reference(result)
    served = json.dumps(result, default=str)
    assert "alloy" in served
    assert "customer-ended-call" in served


@pytest.mark.parametrize("link", UNRESOLVED)
def test_trace_detail_serves_no_attachment_reference_where_the_call_id_names_none(
    trace_detail, unlinked_id, link
):
    result = trace_detail(
        with_attachment_references(linked_attributes(unlinked_id(link)))
    )

    assert_no_attachment_reference(result)
    assert "customer-ended-call" in json.dumps(result, default=str)


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_trace_detail_keeps_the_attachment_references_where_kept(
    trace_detail, organization, workspace, level
):
    call = linked_call(organization, workspace, level)

    result = trace_detail(with_attachment_references(linked_attributes(call.id)))

    assert_attachment_references(result)


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_voice_detail_serves_no_attachment_reference_of_a_withheld_call(
    voice_detail, organization, workspace, level
):
    call = linked_call(organization, workspace, level)

    result = voice_detail(with_attachment_references(linked_attributes(call.id)))

    assert_no_attachment_reference(result)
    assert result["ended_reason"] == "customer-ended-call"
    root, child = result["observation_span"]
    assert root["span_attributes"]["call.status"] == "ended"
    assert child["span_attributes"] == {"tts.voice": "alloy"}


@pytest.mark.parametrize("link", UNRESOLVED)
def test_voice_detail_serves_no_attachment_reference_where_the_call_id_names_none(
    voice_detail, unlinked_id, link
):
    result = voice_detail(
        with_attachment_references(linked_attributes(unlinked_id(link)))
    )

    assert_no_attachment_reference(result)
    assert result["observation_span"][0]["span_attributes"]["call.status"] == "ended"


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_voice_detail_keeps_the_attachment_references_where_kept(
    voice_detail, organization, workspace, level
):
    call = linked_call(organization, workspace, level)

    result = voice_detail(with_attachment_references(linked_attributes(call.id)))

    root = result["observation_span"][0]
    assert root["span_attributes"]["fi.attachment.refs"] == ATTACHMENT_REFS
    assert root["span_attributes"][CONTENT_KEY] == CONTENT_REF


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_the_voice_list_serves_no_attachment_reference_of_a_withheld_call(
    organization, workspace, level
):
    # A row of the voice-call list, as its gate serves it: the row's own
    # attributes on it, and its spans with theirs.
    withheld = with_attachment_references(
        linked_attributes(linked_call(organization, workspace, level).id)
    )
    kept = with_attachment_references(
        linked_attributes(linked_call(organization, workspace, "full").id)
    )
    gate = PageRecordingGate(organization, [withheld, kept])

    rows = []
    for attributes in (withheld, kept):
        entry = {
            **attributes,
            "observation_span": [{"span_attributes": dict(attributes)}],
        }
        gate.payload(entry, attributes)
        rows.append(entry)
    withheld_row, kept_row = rows

    assert_no_attachment_reference(withheld_row)
    assert withheld_row["call.status"] == "ended"
    withheld_span = withheld_row["observation_span"][0]
    assert withheld_span["span_attributes"]["call.status"] == "ended"
    assert kept_row["fi.attachment.refs"] == ATTACHMENT_REFS
    assert kept_row[CONTENT_KEY] == CONTENT_REF
    assert_attachment_references(kept_row["observation_span"])


# --- One lookup per page --------------------------------------------------------


def test_a_page_asks_at_most_twice_however_many_rows(
    organization, workspace, django_assert_num_queries
):
    rows, expected = [], {}
    for level, withheld in (("traces", True), ("full", False), (None, False)):
        for _ in range(3):
            call = linked_call(organization, workspace, level)
            rows.append(linked_attributes(call.id))
            expected[str(call.id)] = withheld
    rows.append(linked_attributes(None))
    rows.append(linked_attributes("not-a-call-id"))

    # One query for the linked calls, one for every run test's level, each in
    # a savepoint of its own (SAVEPOINT and RELEASE SAVEPOINT): 2 x 3.
    with django_assert_num_queries(6):
        gate = PageRecordingGate(organization, rows)
    with django_assert_num_queries(0):
        answers = {
            row[SIMULATION_MARK_KEY]: gate.withholds(row)
            for row in rows
            if SIMULATION_MARK_KEY in row and row[SIMULATION_MARK_KEY] in expected
        }

    assert answers == expected
    assert not gate.withholds(rows[-2])
    assert not gate.withholds(rows[-1])


def test_a_page_with_no_linked_row_asks_nothing(
    organization, django_assert_num_queries
):
    with django_assert_num_queries(0):
        gate = PageRecordingGate(organization, [linked_attributes(None), {}, None])

    assert not gate.withholds_any


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_row_is_withheld_before_its_preview_is_cut(organization, workspace, level):
    from tracer.services.clickhouse.v2.span_selectors import (
        flatten_span_attributes_into_entry,
    )

    call = linked_call(organization, workspace, level)
    attributes = linked_attributes(call.id)
    # A raw provider payload longer than a list cell's preview.
    attributes["raw_log"] = json.dumps(
        {"recordingUrl": PROVIDER_URL, "messages": ["x" * 2000]}
    )
    gate = PageRecordingGate(organization, [attributes])

    entry = {"span_id": "span"}
    flatten_span_attributes_into_entry(entry, {}, gate.attributes(attributes))
    gate.payload(entry, attributes)

    assert_no_recording(entry)
    assert entry["call.status"] == "ended"


# --- One link resolver for every surface ----------------------------------------

# Where a span names its call, other than the ``fi.simulator.call_execution_id``
# attribute: each is read by the one resolver every surface shares.
LINK_PLACES = ("metadata-column", "metadata-attribute", "raw-log", "eval-attributes")


def _linked_elsewhere(place, call_id):
    """A span's attributes, and its metadata column, naming ``call_id`` in
    ``place`` only."""
    attributes = linked_attributes(None)
    metadata = None
    if place == "metadata-column":
        metadata = {"callExecutionId": str(call_id)}
    elif place == "metadata-attribute":
        # Where a collector-routed voice span keeps its call id, as text.
        attributes["metadata"] = json.dumps({"call_execution_id": str(call_id)})
    elif place == "raw-log":
        raw_log = json.loads(attributes["raw_log"])
        raw_log["call_execution_id"] = str(call_id)
        attributes["raw_log"] = json.dumps(raw_log)
    else:
        attributes["eval_attributes"] = json.dumps(
            {"fi": {"simulator": {"call_execution_id": str(call_id)}}}
        )
    assert SIMULATION_MARK_KEY not in attributes
    return attributes, metadata


@pytest.mark.parametrize("branch", ["bare", "physical"])
@pytest.mark.parametrize("place", LINK_PLACES)
@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_span_detail_withholds_a_call_linked_outside_the_link_attribute(
    span_detail, organization, workspace, level, place, branch
):
    # The voice list withholds such a span; the span detail reads the same
    # link with the same resolver.
    call = linked_call(organization, workspace, level)
    attributes, metadata = _linked_elsewhere(place, call.id)

    span = span_detail(attributes, branch, metadata=metadata)

    assert_no_recording(span)
    assert span["span_attributes"]["call.status"] == "ended"


@pytest.mark.parametrize("place", LINK_PLACES)
@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_span_detail_keeps_a_call_linked_outside_the_link_attribute_where_kept(
    span_detail, organization, workspace, level, place
):
    call = linked_call(organization, workspace, level)
    attributes, metadata = _linked_elsewhere(place, call.id)

    span = span_detail(attributes, metadata=metadata)

    assert_unchanged(span["span_attributes"])


@pytest.mark.parametrize("place", LINK_PLACES)
@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_trace_detail_withholds_a_call_linked_outside_the_link_attribute(
    trace_detail, organization, workspace, level, place
):
    call = linked_call(organization, workspace, level)
    attributes, metadata = _linked_elsewhere(place, call.id)

    result = trace_detail(attributes, metadata=metadata)

    assert_no_recording(result)
    assert "alloy" in json.dumps(result, default=str)


@pytest.mark.parametrize("place", LINK_PLACES)
@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_page_withholds_a_row_linked_outside_the_link_attribute(
    organization, workspace, level, place
):
    call = linked_call(organization, workspace, level)
    attributes, metadata = _linked_elsewhere(place, call.id)
    kept = linked_attributes(linked_call(organization, workspace, "full").id)

    gate = PageRecordingGate(
        organization, [attributes, kept], span_metadata=[metadata, None]
    )

    assert gate.withholds(attributes)
    assert not gate.withholds(kept)
    assert_no_recording(gate.attributes(attributes))
    assert_unchanged(gate.attributes(kept))


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_link_that_names_no_call_does_not_hide_one_that_does(
    span_detail, organization, workspace, level
):
    # The attribute names a call of no organization; the metadata names the
    # withheld call. Any link withheld withholds the span.
    call = linked_call(organization, workspace, level)
    attributes = linked_attributes(uuid.uuid4())

    span = span_detail(attributes, metadata={"call_execution_id": str(call.id)})

    assert_no_recording(span)


@pytest.mark.parametrize("query_key", ["test_execution_id", "call_execution_id"])
@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_trace_detail_withholds_a_trace_opened_from_a_no_recording_run(
    trace_detail, organization, workspace, level, query_key
):
    # No span of the trace links the call; the request names the run.
    call = linked_call(organization, workspace, level)
    named = {
        "test_execution_id": call.test_execution_id,
        "call_execution_id": call.id,
    }[query_key]

    result = trace_detail(linked_attributes(None), query={query_key: str(named)})

    assert_no_recording(result)
    assert "alloy" in json.dumps(result, default=str)


@pytest.mark.parametrize("query_key", ["test_execution_id", "call_execution_id"])
@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_trace_detail_opened_from_a_kept_run_cannot_unlock_a_withheld_link(
    trace_detail, organization, workspace, level, query_key
):
    # The run the request names keeps its recordings; the span links a call
    # of another run that keeps none. The named run only ever withholds more.
    kept = linked_call(organization, workspace, level)
    withheld = linked_call(organization, workspace, "traces")
    named = {
        "test_execution_id": kept.test_execution_id,
        "call_execution_id": kept.id,
    }[query_key]

    result = trace_detail(linked_attributes(withheld.id), query={query_key: str(named)})

    assert_no_recording(result)


@pytest.mark.parametrize("query_key", ["test_execution_id", "call_execution_id"])
def test_trace_detail_opened_from_a_kept_run_keeps_the_recording(
    trace_detail, organization, workspace, query_key
):
    call = linked_call(organization, workspace, "full")
    named = {
        "test_execution_id": call.test_execution_id,
        "call_execution_id": call.id,
    }[query_key]

    result = trace_detail(linked_attributes(None), query={query_key: str(named)})

    served = json.dumps(result, default=str)
    for url in ALL_URLS:
        assert url in served


# --- The linked call's own recording URLs ---------------------------------------

CALL_URL = "https://recordings.example.test/call-own-recording.wav"
SNAPSHOT_URL = "https://recordings.example.test/rerun-snapshot.wav"


def _call_with_own_urls(organization, workspace, level):
    """A linked call whose own recording and rerun snapshot are URLs no span
    attribute names a recording."""
    from simulate.models.test_execution import CallExecution, CallExecutionSnapshot

    call = linked_call(organization, workspace, level)
    CallExecution._base_manager.filter(id=call.id).update(recording_url=CALL_URL)
    CallExecutionSnapshot.objects.create(
        call_execution=call,
        rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
        status=call.status,
        recording_url=SNAPSHOT_URL,
    )
    return call


def _own_urls_only(call_id):
    # The call's own recordings under keys that name none, and no key that
    # names a recording at all.
    return {
        SIMULATION_MARK_KEY: str(call_id),
        OTHER_KEY: CALL_URL,
        "gen_ai.audio.previous": SNAPSHOT_URL,
        "call.status": "ended",
    }


@pytest.mark.parametrize("branch", ["bare", "physical"])
@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_span_detail_withholds_the_linked_calls_own_recording_under_any_key(
    span_detail, organization, workspace, level, branch
):
    call = _call_with_own_urls(organization, workspace, level)

    span = span_detail(_own_urls_only(call.id), branch)

    served = json.dumps(span, default=str)
    assert CALL_URL not in served
    assert SNAPSHOT_URL not in served
    assert span["span_attributes"]["call.status"] == "ended"


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_span_detail_keeps_the_linked_calls_own_recording_where_kept(
    span_detail, organization, workspace, level
):
    call = _call_with_own_urls(organization, workspace, level)

    span = span_detail(_own_urls_only(call.id))

    assert span["span_attributes"][OTHER_KEY] == CALL_URL


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_trace_detail_withholds_the_linked_calls_own_recording_under_any_key(
    trace_detail, organization, workspace, level
):
    call = _call_with_own_urls(organization, workspace, level)

    result = trace_detail(_own_urls_only(call.id))

    served = json.dumps(result, default=str)
    assert CALL_URL not in served
    assert SNAPSHOT_URL not in served


def _trace_row():
    # A Postgres trace row holding the call's own recording, a span's
    # recording and a recording field of its own, under keys that name no
    # recording as well as one that does.
    return {
        "metadata": {OTHER_KEY: CALL_URL, "recording_url": STEREO_URL, "note": "kept"},
        "input": {"transcript": "hello", "audio": PROVIDER_URL},
        "output": json.dumps({"summary": "done", "audio": CALL_URL}),
    }


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_trace_detail_withholds_the_postgres_trace_rows_recordings(
    trace_detail, organization, workspace, level
):
    # The spans are withheld; the trace row the header is read from is too,
    # as the shared trace link serves its header.
    call = _call_with_own_urls(organization, workspace, level)

    result = trace_detail(linked_attributes(call.id), trace_row=_trace_row())

    trace = result["trace"]
    served = json.dumps(trace, default=str)
    for url in (CALL_URL, STEREO_URL, PROVIDER_URL):
        assert url not in served
    assert trace["metadata"]["note"] == "kept"
    assert trace["input"]["transcript"] == "hello"
    assert "done" in json.dumps(trace["output"], default=str)
    assert_no_recording(result)


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_trace_detail_keeps_the_postgres_trace_rows_recordings_where_kept(
    trace_detail, organization, workspace, level
):
    call = _call_with_own_urls(organization, workspace, level)

    result = trace_detail(linked_attributes(call.id), trace_row=_trace_row())

    trace = result["trace"]
    assert trace["metadata"][OTHER_KEY] == CALL_URL
    assert trace["metadata"]["recording_url"] == STEREO_URL
    assert trace["input"]["audio"] == PROVIDER_URL


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_page_reads_the_withheld_calls_own_urls_once(
    organization, workspace, level, django_assert_num_queries
):
    rows = []
    for _ in range(3):
        call = _call_with_own_urls(organization, workspace, level)
        rows.append(_own_urls_only(call.id))
    rows.append(linked_attributes(linked_call(organization, workspace, "full").id))
    gate = PageRecordingGate(organization, rows)

    # One query for the calls, one for their snapshots, for the whole page,
    # each in a savepoint of its own (SAVEPOINT and RELEASE SAVEPOINT): 2 x 3.
    with django_assert_num_queries(6):
        served = [gate.attributes(row) for row in rows]
    with django_assert_num_queries(0):
        gate.call_urls()

    for row in served[:3]:
        assert row == {
            SIMULATION_MARK_KEY: row[SIMULATION_MARK_KEY],
            "call.status": "ended",
        }
    assert_unchanged(served[3])


# --- An unknown organization ----------------------------------------------------


def test_a_link_where_the_organization_is_unknown_is_withheld(
    django_assert_num_queries,
):
    from simulate.utils.recording_visibility import (
        linked_call_recordings_kept,
        withheld_linked_call_ids,
    )

    linked = linked_attributes(uuid.uuid4())
    unlinked = linked_attributes(None)

    with django_assert_num_queries(0):
        gate = PageRecordingGate(None, [linked, unlinked])
        served = gate.attributes(linked)

    assert gate.withholds_any
    assert gate.withholds(linked)
    assert_no_recording(served)
    assert served["call.status"] == "ended"
    # A span that names no call is served as it is.
    assert not gate.withholds(unlinked)
    assert gate.attributes(unlinked) is unlinked
    call_id = str(uuid.uuid4())
    assert linked_call_recordings_kept(call_id, None) is False
    assert linked_call_recordings_kept(None, None) is True
    assert withheld_linked_call_ids([f" {call_id} ", None, ""], None) == {call_id}


def test_a_span_for_run_where_the_organization_is_unknown_is_withheld():
    from model_hub.utils.eval_playground_span_context import (
        span_attributes_for_run,
        span_for_run,
    )

    span = {"id": "span", "span_attributes": linked_attributes(uuid.uuid4())}

    assert_no_recording(span_for_run(span, None))
    assert_no_recording(span_attributes_for_run(span["span_attributes"], None))
    unlinked = {"id": "span", "span_attributes": linked_attributes(None)}
    assert span_for_run(unlinked, None) is unlinked


def _unknown_org_attributes():
    # A span naming a call that cannot be looked up, holding what may be the
    # call's own recordings under keys that name no recording, in a value,
    # in free text and in JSON held as text.
    return {
        **_own_urls_only(uuid.uuid4()),
        "notes": f"listen at {CALL_URL} later",
        "gen_ai.payload": json.dumps({"audio": SNAPSHOT_URL, "kept": "yes"}),
        "call.turns": 4,
    }


def _assert_no_url(served):
    text = json.dumps(served, default=str)
    assert "://" not in text
    for url in (CALL_URL, SNAPSHOT_URL):
        assert url not in text


def test_a_span_withheld_where_the_organization_is_unknown_serves_no_url(
    django_assert_num_queries,
):
    # The call's own recording URLs cannot be read without an organization,
    # so a withheld span serves no URL at all, under any key.
    attributes = _unknown_org_attributes()
    unlinked = {**_unknown_org_attributes()}
    del unlinked[SIMULATION_MARK_KEY]

    with django_assert_num_queries(0):
        gate = PageRecordingGate(None, [attributes, unlinked])
        served = gate.attributes(attributes)
        payload = gate.payload(
            {"span_attributes": dict(attributes), "audio": CALL_URL, "name": "c"},
            attributes,
        )
        detail = gate.withhold_all({"observation_span": [dict(attributes)]})

    assert gate.withholds_every_url
    for value in (served, payload, detail):
        _assert_no_url(value)
    assert served["call.status"] == "ended"
    assert served["call.turns"] == 4
    assert "later" in served["notes"]
    assert json.loads(served["gen_ai.payload"]) == {"audio": "", "kept": "yes"}
    assert payload["name"] == "c"
    # A span that names no call is served as it is, its URLs included.
    assert gate.attributes(unlinked) is unlinked


def test_a_span_for_run_where_the_organization_is_unknown_serves_no_url():
    from model_hub.utils.eval_playground_span_context import (
        span_attributes_for_run,
        span_for_run,
        trace_context_for_run,
    )

    attributes = _unknown_org_attributes()
    span = {"id": "span", "span_attributes": attributes}
    trace_context = {"metadata": {"audio": CALL_URL}, "name": "call"}

    _assert_no_url(span_for_run(span, None))
    _assert_no_url(span_attributes_for_run(attributes, None))
    served = trace_context_for_run(
        trace_context,
        [SimpleNamespace(span_attributes=attributes, metadata=None)],
        None,
    )
    _assert_no_url(served)
    assert served["name"] == "call"


def test_trace_spans_withheld_with_every_url_serve_no_url():
    from tracer.services.simulation_recordings import withhold_trace_spans

    spans = [{"span_attributes": _unknown_org_attributes(), "name": "conversation"}]

    withhold_trace_spans(spans, every_url=True)

    _assert_no_url(spans)
    assert spans[0]["name"] == "conversation"


# --- One spelling of a call id --------------------------------------------------


def _spellings(call_id):
    canonical = str(uuid.UUID(str(call_id)))
    return (canonical, canonical.upper(), uuid.UUID(canonical).hex)


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_two_spellings_of_one_call_on_a_page_are_both_withheld(
    organization, workspace, level
):
    from simulate.utils.recording_visibility import withheld_linked_call_ids

    call = _call_with_own_urls(organization, workspace, level)
    rows = [_own_urls_only(spelling) for spelling in _spellings(call.id)]

    gate = PageRecordingGate(organization, rows)

    for row in rows:
        assert gate.withholds(row)
        served = json.dumps(gate.attributes(row), default=str)
        assert CALL_URL not in served
        assert SNAPSHOT_URL not in served
    # Every spelling is one memo key, so none is read as kept.
    withheld = withheld_linked_call_ids(_spellings(call.id), organization)
    assert withheld == {str(call.id)}


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_two_spellings_of_one_kept_call_are_both_kept(organization, workspace, level):
    call = _call_with_own_urls(organization, workspace, level)
    rows = [_own_urls_only(spelling) for spelling in _spellings(call.id)]

    gate = PageRecordingGate(organization, rows)

    for row in rows:
        assert not gate.withholds(row)
        assert gate.attributes(row) is row


def test_the_link_resolver_reads_one_spelling_of_a_call_id():
    from simulate.utils.recording_visibility import canonical_call_id

    call_id = uuid.uuid4()
    spellings = _spellings(call_id)

    links = {
        spelling: span_call_links({SIMULATION_MARK_KEY: f" {spelling} "})[0]
        for spelling in spellings
    }

    assert set(links.values()) == {frozenset({str(call_id)})}
    link, provider = voice_call_links(span_attributes={"callExecutionId": spellings[1]})
    assert link == str(call_id)
    assert provider is None
    assert canonical_call_id(f"{{{spellings[1]}}}") == str(call_id)
    assert canonical_call_id(" not-a-call-id ") == "not-a-call-id"
    assert canonical_call_id("  ") is None
    assert canonical_call_id(None) is None


# --- One reader of the provider call id -----------------------------------------

# Each provider's raw call log, and the call id the voice list reads from it
# (the processed log's ``call_id``).
PROVIDER_RAW_LOGS = {
    "vapi": ({"id": "vapi-call", "status": "ended"}, "vapi-call"),
    "retell": ({"call_id": "retell-call", "call_status": "ended"}, "retell-call"),
    "bland": ({"call_id": "bland-call", "status": "completed"}, "bland-call"),
    "eleven_labs": (
        {"conversation_id": "conv-call", "status": "done", "agent_id": "agent"},
        "conv-call",
    ),
    "twilio": ({"sid": "CA-call", "status": "completed", "to": "+1"}, "CA-call"),
}


@pytest.mark.parametrize("encoding", ["object", "text"])
@pytest.mark.parametrize("provider", sorted(PROVIDER_RAW_LOGS))
def test_every_surface_reads_one_provider_call_id(provider, encoding):
    raw_log, expected = PROVIDER_RAW_LOGS[provider]
    raw = raw_log if encoding == "object" else json.dumps(raw_log)

    assert span_provider_call_id(raw) == expected
    # The surfaces that read the raw log alone (span, trace, shared link,
    # playground) and the voice surfaces that read the processed log.
    assert span_call_links({"raw_log": raw})[1] == expected
    assert span_call_links({}, raw_log=raw)[1] == expected
    assert voice_call_links(raw_log=raw)[1] == expected
    assert span_call_links({}, processed_log={"call_id": expected})[1] == expected


@pytest.mark.parametrize("provider", ["bland", "eleven_labs", "twilio"])
def test_the_raw_log_call_id_is_the_processed_logs(provider):
    from tracer.services.observability_providers import ObservabilityService

    raw_log, expected = PROVIDER_RAW_LOGS[provider]
    process = {
        "bland": ObservabilityService._process_bland_raw,
        "eleven_labs": ObservabilityService._process_eleven_labs_raw,
        "twilio": ObservabilityService._process_twilio_raw,
    }[provider]

    assert process(raw_log)["call_id"] == expected == span_provider_call_id(raw_log)


@pytest.mark.parametrize("provider", ["eleven_labs", "twilio"])
@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_span_linked_by_its_provider_call_id_alone_is_withheld(
    organization, workspace, level, provider
):
    from simulate.models.test_execution import CallExecution

    call = linked_call(organization, workspace, level)
    raw_log, provider_id = PROVIDER_RAW_LOGS[provider]
    CallExecution._base_manager.filter(id=call.id).update(
        service_provider_call_id=provider_id
    )
    attributes = {
        "raw_log": json.dumps({**raw_log, "recording_url": RECORDING_URL}),
        "call.status": "ended",
    }

    gate = PageRecordingGate(organization, [attributes])

    assert gate.withholds(attributes)
    assert_no_recording(gate.attributes(attributes))


# --- The session mapping gate, batched by trace ---------------------------------


def test_the_session_mapping_gate_asks_once_per_trace_however_many_calls(
    organization, workspace, monkeypatch, django_assert_num_queries
):
    from model_hub.utils.eval_playground_span_context import span_recordings_withheld
    from tracer.utils import eval as eval_utils

    rows, withheld = [], []
    for level in ("traces", "full", None, "traces", "full", None):
        call = linked_call(organization, workspace, level)
        rows.append(linked_attributes(call.id))
        withheld.append(level == "traces")
    spans = [SimpleNamespace(attributes=row) for row in rows]
    # Spans linked in their metadata column only, as the span list and span
    # detail read them: one of a run that keeps no recordings, one that does.
    for level in ("traces", "full"):
        call = linked_call(organization, workspace, level)
        rows.append(linked_attributes(None))
        withheld.append(level == "traces")
        spans.append(
            SimpleNamespace(
                attributes=rows[-1], metadata={"call_execution_id": str(call.id)}
            )
        )
    # The accessor builds a new dict for every read, as the real one may.
    monkeypatch.setattr(
        "tracer.utils.attribute_accessor.get_span_attributes",
        lambda span: dict(span.attributes),
    )

    # These spans carry no trace id, so each is gated by its own links; a
    # trace gated as a whole is covered below.
    with span_recordings_withheld(organization):
        # The links, the levels, and the withheld calls' own URLs and their
        # snapshots: once for the trace, each in a savepoint of its own
        # (SAVEPOINT and RELEASE SAVEPOINT): 4 x 3.
        with django_assert_num_queries(12):
            eval_utils._prime_span_attributes_gate(spans)
        with django_assert_num_queries(0):
            served = [eval_utils._gated_span_attributes(span) for span in spans]

    for row, is_withheld in zip(served, withheld, strict=True):
        if is_withheld:
            assert_no_recording(row)
            assert row["call.status"] == "ended"
        else:
            assert_unchanged(row)
    # Outside the block nothing is primed or gated.
    with django_assert_num_queries(0):
        eval_utils._prime_span_attributes_gate(spans)


def ch_span(trace_id, project_id, attributes, metadata, *, start=SPAN_START, extra=""):
    """A span row as the ClickHouse trace read returns it, the metadata column
    as JSON text (``toJSONString``); lean unless ``extra``, its
    attributes_extra as JSON text, is given."""
    from tracer.services.clickhouse.v2.span_reader import CHSpan

    return CHSpan(
        id=uuid.uuid4().hex[:16],
        project_id=project_id,
        trace_id=trace_id,
        parent_span_id="",
        name="conversation",
        observation_type="conversation",
        operation_name="",
        start_time=start,
        end_time=start + timedelta(seconds=30),
        latency_ms=30_000,
        model="",
        provider="vapi",
        prompt_tokens=0,
        completion_tokens=0,
        total_tokens=0,
        cost=0.0,
        status="OK",
        status_message="",
        org_id=None,
        project_version_id=None,
        end_user_id=None,
        trace_session_id=None,
        prompt_version_id=None,
        prompt_label_id=None,
        custom_eval_config_id=None,
        input="",
        output="",
        tags="[]",
        span_events="",
        metadata=metadata,
        resource_attrs="",
        attributes_extra=extra,
        attrs_string=attributes,
    )


@pytest.mark.parametrize("level", ["traces", "full"])
@pytest.mark.parametrize("shape", ["flat", "nested"])
def test_the_session_mapping_gate_reads_the_metadata_of_a_clickhouse_span(
    organization, workspace, monkeypatch, shape, level
):
    """On the ClickHouse read source a trace's spans are built from their rows
    (``_construct_from_chspan``): a span linked to its call in its metadata
    column only is gated as on Postgres. A trace is gated as a whole, so each
    trace here holds the one linked span."""
    from model_hub.utils.eval_playground_span_context import span_recordings_withheld
    from tracer.services.clickhouse.v2.eval_loader import eval_read_source
    from tracer.utils import eval as eval_utils

    trace = SimpleNamespace(id=str(uuid.uuid4()), project_id=str(uuid.uuid4()))
    call = linked_call(organization, workspace, level)
    link = {"call_execution_id": str(call.id)}
    metadata = [link if shape == "flat" else {"fi": {"simulator": link}}]
    rows = [
        ch_span(
            trace.id, trace.project_id, linked_attributes(None), json.dumps(metadata[0])
        )
    ]
    withheld = [level == "traces"]

    class Reader:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def list_by_trace(self, trace_id, *, include_heavy, project_id=None):
            assert (trace_id, project_id) == (trace.id, trace.project_id)
            return rows

    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", Reader)

    with eval_read_source("clickhouse"), span_recordings_withheld(organization):
        spans = eval_utils._ordered_trace_spans(trace)
        served = [eval_utils._gated_span_attributes(span) for span in spans]

    assert [span.id for span in spans] == [row.id for row in rows]
    assert [span.metadata for span in spans] == metadata
    for row, is_withheld in zip(served, withheld, strict=True):
        if is_withheld:
            assert_no_recording(row)
            assert row["call.status"] == "ended"
        else:
            assert_unchanged(row)


# Where the ClickHouse adapter keeps a span's link outside its text attributes:
# an object-valued attribute (a raw provider log held as an object) and the eval
# attributes column both go to attributes_extra, which only a heavy read loads.
EXTRA_LINK_PLACES = ("raw-log", "raw-log-provider-id", "eval-attributes")


def _linked_in_attributes_extra(place, call):
    """A span's text attributes, recording URLs among them, and its
    attributes_extra as JSON text, naming ``call`` in ``place`` only."""
    from simulate.models.test_execution import CallExecution

    text_attributes = linked_attributes(None)
    raw_log = json.loads(text_attributes.pop("raw_log"))
    extra = {"raw_log": raw_log}
    if place == "raw-log":
        raw_log["call_execution_id"] = str(call.id)
    elif place == "raw-log-provider-id":
        provider_id = f"provider-{uuid.uuid4().hex}"
        CallExecution._base_manager.filter(id=call.id).update(
            service_provider_call_id=provider_id
        )
        raw_log["id"] = provider_id
    else:
        extra["eval_attributes"] = {
            "fi": {"simulator": {"call_execution_id": str(call.id)}}
        }
    assert SIMULATION_MARK_KEY not in text_attributes
    return text_attributes, json.dumps(extra)


def _trace_reader(lean_rows, heavy_rows, calls):
    """A ClickHouse reader of one trace that records every read in ``calls``:
    lean rows unless the read asks for the heavy columns. Its session holds
    the one trace."""

    class Reader:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def list_by_trace(self, trace_id, *, include_heavy, project_id=None):
            calls.append(("list_by_trace", trace_id, project_id, include_heavy))
            return heavy_rows if include_heavy else lean_rows

        def list_by_trace_ids(
            self, trace_ids, *, project_id=None, include_heavy=True, limit=None
        ):
            read = ("list_by_trace_ids", tuple(trace_ids), project_id, include_heavy)
            calls.append((*read, limit))
            return list(heavy_rows if include_heavy else lean_rows)[:limit]

        def trace_spans(self, trace_ids, *, project_id=None, columns, per_trace_limit):
            read = ("trace_spans", tuple(trace_ids), project_id, tuple(columns))
            calls.append((*read, per_trace_limit))
            return [
                {column: getattr(row, column) for column in columns}
                for row in heavy_rows
            ][:per_trace_limit]

        def list_by_ids(self, span_ids, *, include_heavy=True, project_id=None):
            calls.append(("list_by_ids", tuple(span_ids), project_id, include_heavy))
            return [row for row in heavy_rows if row.id in span_ids]

        def session_trace_ids(self, project_id, session_id):
            calls.append(("session_trace_ids", project_id, session_id))
            return list(dict.fromkeys(row.trace_id for row in heavy_rows))

        def per_trace_root_span_start_times(self, trace_ids, *, project_ids=None):
            calls.append(("per_trace_root_span_start_times", tuple(trace_ids)))
            return dict.fromkeys(trace_ids, SPAN_START)

    return Reader


@pytest.mark.parametrize("level", ["traces", "full"])
@pytest.mark.parametrize("place", EXTRA_LINK_PLACES)
def test_the_session_mapping_gate_reads_the_attributes_extra_of_a_clickhouse_span(
    organization, workspace, monkeypatch, place, level
):
    """On the ClickHouse read source the gated mapping reads every span of the
    trace with its attributes_extra: a span linked to its call there only is
    gated, though its recording URLs are text attributes a lean read serves.
    A trace is gated as a whole, so each trace here holds the one linked
    span."""
    from model_hub.utils.eval_playground_span_context import span_recordings_withheld
    from tracer.services.clickhouse.v2.eval_loader import eval_read_source
    from tracer.utils import eval as eval_utils

    trace = SimpleNamespace(id=str(uuid.uuid4()), project_id=str(uuid.uuid4()))
    call = linked_call(organization, workspace, level)
    text_attributes, extra = _linked_in_attributes_extra(place, call)
    heavy_rows = [
        ch_span(trace.id, trace.project_id, text_attributes, "{}", extra=extra)
    ]
    withheld = [level == "traces"]
    lean_rows = [replace(row, attributes_extra="") for row in heavy_rows]
    calls = []
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_reader",
        _trace_reader(lean_rows, heavy_rows, calls),
    )

    with eval_read_source("clickhouse"), span_recordings_withheld(organization):
        spans = eval_utils._ordered_trace_spans(trace)
        served = [eval_utils._gated_span_attributes(span) for span in spans]

    # One read of the whole trace with its heavy columns.
    assert calls == [("list_by_trace", trace.id, trace.project_id, True)]
    assert [span.id for span in spans] == [row.id for row in heavy_rows]
    for row, is_withheld in zip(served, withheld, strict=True):
        assert isinstance(row["raw_log"], dict)
        if is_withheld:
            assert_no_recording(row)
            assert row["call.status"] == "ended"
        else:
            assert row["recording_url"] == RECORDING_URL
            assert row[OTHER_KEY] == RECORDING_URL
            assert row["raw_log"]["recordingUrl"] == PROVIDER_URL


def _session_of_one_trace(organization, workspace, monkeypatch, level):
    """A session of one trace on the ClickHouse read source: a root span
    linked to a call at ``level`` and a child span that links none
    (``CHILD_ATTRIBUTES``). Returns the session, the trace and the list every
    read of the session and of the trace is recorded in."""
    call = linked_call(organization, workspace, level)
    trace = SimpleNamespace(id=str(uuid.uuid4()), project_id=str(uuid.uuid4()))
    rows = [
        ch_span(trace.id, trace.project_id, linked_attributes(call.id), "{}"),
        ch_span(
            trace.id,
            trace.project_id,
            dict(CHILD_ATTRIBUTES),
            "{}",
            start=SPAN_START + timedelta(minutes=1),
        ),
    ]
    calls = []
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_reader", _trace_reader(rows, rows, calls)
    )

    def get_trace(trace_id, **_kwargs):
        calls.append(("get_trace", trace_id))
        return trace

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.eval_loader.get_trace", get_trace
    )
    session = SimpleNamespace(id=str(uuid.uuid4()), project_id=trace.project_id)
    return session, trace, calls


@pytest.mark.parametrize("level", ["traces", "full"])
def test_the_session_mapping_gate_serves_a_child_span_as_its_trace_is_served(
    organization, workspace, monkeypatch, level
):
    """A child span that links no call itself is read without recordings
    where its trace's root links a withheld call, as the trace detail serves
    it, and as it is where the call keeps them."""
    from model_hub.utils.eval_playground_span_context import span_recordings_withheld
    from tracer.services.clickhouse.v2.eval_loader import eval_read_source
    from tracer.utils import eval as eval_utils

    session, _, _ = _session_of_one_trace(organization, workspace, monkeypatch, level)

    with eval_read_source("clickhouse"), span_recordings_withheld(organization):
        audio = eval_utils._resolve_session_path(
            session, "traces.0.spans.1.span_attributes.tts.audio"
        )
        voice = eval_utils._resolve_session_path(
            session, "traces.0.spans.1.span_attributes.tts.voice"
        )

    assert voice == "alloy"
    if level == "traces":
        assert audio is eval_utils._MISSING
    else:
        assert audio == RECORDING_URL


def test_the_session_mapping_reads_a_trace_once_however_many_paths_walk_it(
    organization, workspace, monkeypatch
):
    from model_hub.utils.eval_playground_span_context import span_recordings_withheld
    from tracer.services.clickhouse.v2.eval_loader import eval_read_source
    from tracer.utils import eval as eval_utils

    session, trace, calls = _session_of_one_trace(
        organization, workspace, monkeypatch, "traces"
    )

    with eval_read_source("clickhouse"), span_recordings_withheld(organization):
        status_value = eval_utils._resolve_session_path(
            session, "traces.0.spans.0.span_attributes.call.status"
        )
        voice = eval_utils._resolve_session_path(
            session, "traces.0.spans.1.span_attributes.tts.voice"
        )

    assert (status_value, voice) == ("ended", "alloy")
    # For both paths: one read of the session's traces, their order and the
    # trace, and one read of the trace's spans with their heavy columns.
    assert calls == [
        ("session_trace_ids", trace.project_id, session.id),
        ("per_trace_root_span_start_times", (trace.id,)),
        ("get_trace", trace.id),
        ("list_by_trace", trace.id, trace.project_id, True),
    ]
    # Both memos are the block's own, and reset when it exits.
    assert eval_utils._trace_span_memo.get() is None
    assert eval_utils._session_traces_memo.get() is None


@pytest.mark.parametrize("heavy_ids", [False, True])
def test_without_a_gate_the_clickhouse_trace_read_stays_lean(monkeypatch, heavy_ids):
    """Eval tasks set no gate: the trace is read lean, with only the spans a
    lean-first wrapper names read again with their heavy columns."""
    from tracer.services.clickhouse.v2.eval_loader import eval_read_source
    from tracer.utils import eval as eval_utils

    trace = SimpleNamespace(id=str(uuid.uuid4()), project_id=str(uuid.uuid4()))
    text_attributes, extra = _linked_in_attributes_extra(
        "raw-log", SimpleNamespace(id=uuid.uuid4())
    )
    heavy_row = ch_span(trace.id, trace.project_id, text_attributes, "{}", extra=extra)
    lean_row = replace(heavy_row, attributes_extra="")
    calls = []
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_reader",
        _trace_reader([lean_row], [heavy_row], calls),
    )

    token = eval_utils._heavy_span_ids.set(
        frozenset({heavy_row.id}) if heavy_ids else None
    )
    try:
        with eval_read_source("clickhouse"):
            assert eval_utils._span_attributes_gate.get() is None
            spans = eval_utils._ordered_trace_spans(trace)
    finally:
        eval_utils._heavy_span_ids.reset(token)

    lean_read = ("list_by_trace", trace.id, trace.project_id, False)
    if heavy_ids:
        named_read = ("list_by_ids", (heavy_row.id,), trace.project_id, True)
        assert calls == [lean_read, named_read]
        assert isinstance(spans[0].span_attributes["raw_log"], dict)
    else:
        assert calls == [lean_read]
        assert "raw_log" not in spans[0].span_attributes
    assert [span.id for span in spans] == [heavy_row.id]
    assert spans[0].span_attributes["recording_url"] == RECORDING_URL


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"call_execution_id": "abc"}', {"call_execution_id": "abc"}),
        (json.dumps(json.dumps({"a": 1})), {"a": 1}),
        ("{}", {}),
        ("", None),
        ("   ", None),
        (None, None),
        ("{not json", None),
        ("[1, 2]", None),
        ('"text"', None),
        pytest.param("1" * 5000, None, id="long-digits"),
    ],
)
def test_the_clickhouse_metadata_column_reads_as_the_postgres_field(raw, expected):
    from tracer.services.clickhouse.v2.eval_loader import (
        _ch_span_metadata,
        _construct_from_chspan,
    )

    assert _ch_span_metadata(raw) == expected
    span = _construct_from_chspan(
        ch_span(str(uuid.uuid4()), str(uuid.uuid4()), {}, raw)
    )
    assert span.metadata == expected
