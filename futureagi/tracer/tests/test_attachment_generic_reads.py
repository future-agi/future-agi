"""Attachment references on generic reads.

Span attributes under the attachment namespace (``fi.attachment.*``) are
never served by a generic attribute output: the list and export row
builders, the span serializer behind the raw span reads, the session list
and the attribute value reads. A reference held in span content
(``fi-attachment:``) is left out of every list, export and raw read, on
every trace, and of the trace comparison, its trace headers and every span
entry under them included. Attachments reach a client only through the
authorized projection of the detail reads and the attachment routes; the
detail reads of an allowed trace keep their references
(``test_simulation_call_recordings``: trace and voice detail, kept levels).
"""

import json
from types import SimpleNamespace

import pytest
from rest_framework import status

from simulate.utils.recording_visibility import (
    names_attachment,
    without_attachment_attributes,
)
from tracer.models.observation_span import ObservationSpan
from tracer.serializers.observation_span import ObservationSpanSerializer
from tracer.serializers.span_attributes import (
    SpanAttributeDetailQuerySerializer,
    SpanAttributeValuesQuerySerializer,
)
from tracer.services.clickhouse.v2.span_reader import merge_span_attributes
from tracer.services.clickhouse.v2.span_selectors import (
    flatten_span_attributes_into_entry,
)
from tracer.views.trace import (
    _serve_span_tree_without_attachments,
    _serve_trace_rows_without_attachments,
    _voice_call_export_projection,
)
from tracer.views.trace_session import _serve_session_rows_without_attachments

pytestmark = [pytest.mark.django_db, pytest.mark.unit]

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
        }
    ],
    separators=(",", ":"),
    sort_keys=True,
)
CONTENT_REF = f"fi-attachment:{OCCURRENCE_ID}"
# A custom attribute that holds a reference, outside the skipped message keys.
MEDIA_KEY = "media.audio"
RECORDING_URL = "https://audio.example.test/call.wav"
PROJECT_ID = "2c9d6a51-7e3b-4f08-9a1c-5d4e3f2a1b0c"
MESSAGES = json.dumps(
    [
        {
            "role": "assistant",
            "content": [
                {"type": "audio", "audio": CONTENT_REF},
                {"type": "text", "text": "Here it is."},
            ],
        }
    ]
)
# The part keeps its type; the reference it held is left out.
SERVED_MESSAGES = [
    {
        "role": "assistant",
        "content": [{"type": "audio"}, {"type": "text", "text": "Here it is."}],
    }
]


def attachment_attributes():
    """A span's attributes, with its attachment references among them."""
    return {
        "call.status": "ended",
        "recording_url": RECORDING_URL,
        "fi.attachment.schema_version": 1,
        "fi.attachment.refs": ATTACHMENT_REFS,
        MEDIA_KEY: CONTENT_REF,
        "payload": json.dumps({"turn": 2, "parts": [CONTENT_REF]}),
    }


def assert_no_attachment_reference(value):
    served = json.dumps(value, default=str).lower()
    assert "fi.attachment." not in served
    assert "fi-attachment:" not in served
    assert ATTACHMENT_ID not in served
    assert OCCURRENCE_ID not in served


def assert_kept(attributes):
    """What a generic read serves of ``attachment_attributes()``."""
    assert attributes["call.status"] == "ended"
    # Recording URLs are left to the recording gate, not to this filter.
    assert attributes["recording_url"] == RECORDING_URL
    assert json.loads(attributes["payload"]) == {"turn": 2, "parts": []}


# --- Every attribute output --------------------------------------------------------


def _flattened_list_row():
    entry = {"span_id": "0123456789abcdef"}
    attributes = attachment_attributes()
    row = {
        "attrs_string": {
            key: value for key, value in attributes.items() if isinstance(value, str)
        },
        "attrs_number": {"fi.attachment.schema_version": 1},
        "attrs_bool": {},
        "attributes_extra": json.dumps({"fi.attachment.session": "s-1"}),
    }
    flatten_span_attributes_into_entry(entry, row)
    return entry


def _flattened_given_attributes():
    entry = {"trace_id": "t-1"}
    flatten_span_attributes_into_entry(entry, {}, attachment_attributes())
    return entry


def _serialized_span_attributes():
    span = ObservationSpan(
        id="0123456789abcdef",
        name="call",
        observation_type="conversation",
        span_attributes=attachment_attributes(),
        input=MESSAGES,
        output={"audio": CONTENT_REF, "text": "done"},
        metadata={"fi.attachment.refs": ATTACHMENT_REFS, "turn": 1},
        span_events=[{"name": "played", "attributes": {"uri": CONTENT_REF}}],
    )
    return ObservationSpanSerializer(span).data


def _serialized_eval_attributes():
    span = ObservationSpan(
        id="0123456789abcdef",
        name="call",
        observation_type="conversation",
        span_attributes={},
        eval_attributes=attachment_attributes(),
    )
    return ObservationSpanSerializer(span).data


def _list_row():
    return without_attachment_attributes(
        {"trace_id": "t-1", "input": MESSAGES, **attachment_attributes()}
    )


def _session_row():
    row = {
        "session_id": "s-1",
        "first_message": MESSAGES,
        "last_message": CONTENT_REF,
        **attachment_attributes(),
    }
    _serve_session_rows_without_attachments(
        SimpleNamespace(data={"result": {"table": [row]}})
    )
    return row


def _voice_export_row():
    rows, fieldnames = _voice_call_export_projection(
        [_list_row()],
        attribute_keys=["fi.attachment.refs", MEDIA_KEY, "call.status"],
    )
    (row,) = rows
    assert not any(names_attachment(name) for name in fieldnames)
    return row


@pytest.mark.parametrize(
    "emitted",
    [
        pytest.param(_flattened_list_row, id="list-row-flatten"),
        pytest.param(_flattened_given_attributes, id="list-row-gated-attributes"),
        pytest.param(_serialized_span_attributes, id="span-serializer"),
        pytest.param(_serialized_eval_attributes, id="span-serializer-eval-fallback"),
        pytest.param(_list_row, id="list-and-export-row"),
        pytest.param(_session_row, id="session-list-and-export"),
        pytest.param(_voice_export_row, id="voice-export"),
    ],
)
def test_no_attribute_output_serves_an_attachment_reference(emitted):
    served = emitted()

    assert_no_attachment_reference(served)
    assert not any(names_attachment(key) for key in served)


def test_a_list_row_keeps_every_other_attribute():
    entry = _flattened_given_attributes()

    assert set(entry) == {"trace_id", "call.status", "recording_url", "payload"}
    assert_kept(entry)


def test_the_span_serializer_keeps_every_other_attribute_and_content():
    data = _serialized_span_attributes()

    assert set(data["span_attributes"]) == {"call.status", "recording_url", "payload"}
    assert_kept(data["span_attributes"])
    assert json.loads(data["input"]) == SERVED_MESSAGES
    assert data["output"] == {"text": "done"}
    assert data["metadata"] == {"turn": 1}
    # An object whose ``uri`` is a reference is left out whole.
    assert data["span_events"] == [{"name": "played"}]
    assert_kept(_serialized_eval_attributes()["span_attributes"])


def test_the_merge_the_detail_reads_use_keeps_the_references():
    # The trace and span detail reads build their attributes with this merge,
    # and serve them as the recording gate decides; the filter is not in it.
    attributes = merge_span_attributes(
        {"fi.attachment.refs": ATTACHMENT_REFS, MEDIA_KEY: CONTENT_REF},
        {},
        {},
        "{}",
    )

    assert attributes["fi.attachment.refs"] == ATTACHMENT_REFS
    assert attributes[MEDIA_KEY] == CONTENT_REF


# --- Content of lists, exports and raw reads ---------------------------------------


def test_trace_rows_serve_no_content_reference():
    rows = [
        {
            "id": "t-1",
            "name": "call",
            "input": MESSAGES,
            "output": CONTENT_REF,
            "metadata": {"fi.attachment.refs": ATTACHMENT_REFS, "turn": 1},
        },
        "not a row",
    ]

    _serve_trace_rows_without_attachments(rows)

    row = rows[0]
    assert_no_attachment_reference(row)
    assert json.loads(row["input"]) == SERVED_MESSAGES
    assert row["output"] is None
    assert row["metadata"] == {"turn": 1}
    assert row["name"] == "call"


def test_session_rows_serve_no_content_reference():
    row = _session_row()

    assert json.loads(row["first_message"]) == SERVED_MESSAGES
    assert "last_message" not in row
    assert_kept(row)


# --- Trace comparison --------------------------------------------------------------


def test_the_trace_comparison_serves_no_content_reference_in_its_header(
    auth_client, project, project_version, monkeypatch
):
    from tracer.models.trace import Trace

    class _NoSpans:
        """The trace store the comparison's recording gate reads: no span."""

        def execute_ch_query(self, query, params, **kwargs):
            return SimpleNamespace(data=[])

    monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", _NoSpans)
    Trace.objects.create(
        project=project,
        project_version=project_version,
        name="call",
        input=MESSAGES,
        output=CONTENT_REF,
        metadata={"fi.attachment.refs": ATTACHMENT_REFS, "turn": 1},
    )

    response = auth_client.post(
        "/tracer/trace/compare_traces/",
        {"project_version_ids": [str(project_version.id)]},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["total_traces"] == 1
    assert_no_attachment_reference(result)
    header = result["trace_comparison"][str(project_version.id)]
    assert json.loads(header["input"]) == SERVED_MESSAGES
    assert header["output"] is None
    assert header["metadata"] == {"turn": 1}
    assert header["name"] == "call"


def test_every_span_entry_of_a_comparison_serves_no_content_reference():
    # The descendants of a root span are built from the rows read for them,
    # not by the span serializer: their content is filtered as a root's is.
    events = [{"name": "played", "attributes": {"uri": CONTENT_REF}}]
    grandchild = {
        "observation_span": {
            "id": "grandchild",
            "output": {"audio": CONTENT_REF, "text": "done"},
            "span_events": events,
        },
        "children": [],
    }
    child = {
        "observation_span": {
            "id": "child",
            "name": "tts",
            "span_events": json.dumps(events),
        },
        "children": [grandchild],
    }
    root = {
        "observation_span": {
            "id": "root",
            "input": MESSAGES,
            "metadata": {"fi.attachment.refs": ATTACHMENT_REFS, "turn": 1},
        },
        "children": [child],
    }
    # A root whose descendants could not be read.
    unread = {
        "observation_span": {"id": "unread", "output": CONTENT_REF},
        "children": None,
    }

    _serve_span_tree_without_attachments([root, unread, "not an entry"])

    assert_no_attachment_reference([root, unread])
    assert json.loads(root["observation_span"]["input"]) == SERVED_MESSAGES
    assert root["observation_span"]["metadata"] == {"turn": 1}
    assert child["observation_span"]["name"] == "tts"
    # An object whose ``uri`` is a reference is left out whole.
    assert json.loads(child["observation_span"]["span_events"]) == [{"name": "played"}]
    assert grandchild["observation_span"]["output"] == {"text": "done"}
    assert grandchild["observation_span"]["span_events"] == [{"name": "played"}]
    assert unread["observation_span"]["output"] is None


# --- Attribute value reads ---------------------------------------------------------


@pytest.mark.parametrize(
    "serializer",
    [SpanAttributeValuesQuerySerializer, SpanAttributeDetailQuerySerializer],
)
@pytest.mark.parametrize(
    "key", ["fi.attachment.refs", "fi.attachment.schema_version", "FI.Attachment.refs"]
)
def test_attachment_keys_are_not_read_as_attribute_values(serializer, key):
    request = serializer(data={"project_id": PROJECT_ID, "key": key})

    assert not request.is_valid()
    assert "key" in request.errors


@pytest.mark.parametrize(
    "serializer",
    [SpanAttributeValuesQuerySerializer, SpanAttributeDetailQuerySerializer],
)
def test_other_keys_are_read_as_before(serializer):
    request = serializer(data={"project_id": PROJECT_ID, "key": "call.status"})

    assert request.is_valid(), request.errors
