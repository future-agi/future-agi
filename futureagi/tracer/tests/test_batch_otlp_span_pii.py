"""PII redaction on the batch OTLP ingest path (bulk_create_observation_span_task).

The task runs over spans as its request parser returns them, up to its first
write, with stand-in engines that recognise only emails. What it would store is
compared with what bulk create's row scrubber stores for the same value.
"""

import copy
import json
import re
import uuid
from collections import Counter
from types import SimpleNamespace
from unittest import mock

import pytest
from django.test import override_settings
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)
from structlog.testing import capture_logs

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.custom_models import CustomAIModel
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.deterministic_id import deterministic_end_user_id
from tracer.tests.id_tokens import (
    TEST_ID_TOKEN_SECRET,
    assert_collision_logged,
    expected_id_token,
)
from tracer.utils import pii_scrubber, trace_ingestion
from tracer.utils.create_otel_span import (
    create_single_otel_span,
    scrub_converted_otel_span,
    scrub_pii_in_span_rows,
)
from tracer.utils.otel import NumberFieldError

pytestmark = pytest.mark.django_db

EMAIL = "jane.doe@example.com"
EMAIL_2 = "john.roe@example.com"
TOKEN = "<EMAIL_ADDRESS>"
CARD_IDS = ("4111111111111111", "5555555555554444")
# As Presidio reads an email, a local part can hold letters and "-", so an id
# such as "span-<email>" is one email whole. Ids here put ":" before an email.
_EMAIL_PATTERN = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def _scrub(text, *, strict=False):
    """Stands in for Presidio: each email becomes its token."""
    return _EMAIL_PATTERN.sub(TOKEN, text)


def _find(*, text, **_kwargs):
    """Stands in for Presidio's analyzer, which ids are scanned with: each email
    is one hit."""
    return [
        SimpleNamespace(
            entity_type="EMAIL_ADDRESS", start=hit.start(), end=hit.end(), score=1
        )
        for hit in _EMAIL_PATTERN.finditer(text)
    ]


@pytest.fixture(autouse=True)
def engines():
    analyzer = mock.Mock()
    analyzer.analyze = mock.Mock(side_effect=_find)
    with (
        override_settings(ID_TOKEN_SECRET=TEST_ID_TOKEN_SECRET),
        mock.patch.object(pii_scrubber, "_ensure_engines", return_value=True),
        mock.patch.object(pii_scrubber, "_analyzer", analyzer),
        mock.patch.object(pii_scrubber, "scrub_pii_in_string", side_effect=_scrub),
    ):
        yield


def _project(organization, workspace, *, redaction):
    return Project.objects.create(
        name=f"pii-batch-span-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={"pii_redaction_enabled": redaction},
    )


def _batch_span(project, **attributes):
    """A span as the request parser returns it, with *attributes*."""
    resource = {
        "project_name": project.name,
        "project_type": "observe",
        "service.name": "svc",
    }
    return {
        "resource": {"attributes": resource},
        "scope": {},
        "trace_id": uuid.uuid4().hex,
        "span_id": uuid.uuid4().hex[:16],
        "name": "chat",
        "start_time": 1_700_000_000_000_000_000,
        "end_time": 1_700_000_001_000_000_000,
        "attributes": {"fi.span.kind": "LLM", **attributes},
        "events": [],
        "links": [],
        "dropped_events_count": 0,
        "dropped_links_count": 0,
        "status": "OK",
        "status_message": None,
        "parent_id": None,
        "project_name": project.name,
        "project_type": "observe",
        "project_version_name": None,
        "project_version_id": None,
        "latency": 1000,
        "eval_tags": None,
        "metadata": None,
        "session_name": None,
    }


class _Stopped(Exception):
    """Raised in place of the task's first write."""


def _converted(spans, organization, workspace):
    """What the task would store for *spans*: its converted spans, read where it
    starts writing."""
    captured = []

    def stop(parsed_data_list):
        captured.extend(parsed_data_list)
        raise _Stopped

    task = trace_ingestion.bulk_create_observation_span_task
    with (
        mock.patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=True),
        mock.patch.object(
            trace_ingestion.payload_storage, "retrieve", return_value=b"x"
        ),
        mock.patch.object(trace_ingestion, "deserialize_trace_payload"),
        mock.patch.object(trace_ingestion, "_parse_otel_request", return_value=spans),
        mock.patch.object(trace_ingestion, "_fetch_or_create_traces", side_effect=stop),
        pytest.raises(_Stopped),
    ):
        task._original_func(
            "payload:in", str(organization.id), None, str(workspace.id), "protobuf"
        )
    return captured


@pytest.mark.parametrize("redact", [True, False])
def test_serialized_nested_attributes_reach_both_stored_columns(
    organization, workspace, user, monkeypatch, redact
):
    project = _project(organization, workspace, redaction=redact)
    request = ExportTraceServiceRequest()
    resource = request.resource_spans.add()
    for key, value in (("project_name", project.name), ("project_type", "observe")):
        resource.resource.attributes.add(key=key).value.string_value = value
    span_id = bytes.fromhex("00f067aa0ba902b7")
    span = resource.scope_spans.add().spans.add(
        trace_id=uuid.uuid4().bytes,
        span_id=span_id,
        name="nested attributes",
        start_time_unix_nano=1_700_000_000_000_000_000,
        end_time_unix_nano=1_700_000_001_000_000_000,
    )
    array = span.attributes.add(key="turns").value.array_value
    mapping = array.values.add().kvlist_value
    for key in ("query", "note"):
        mapping.values.add(key=key).value.string_value = EMAIL
    payload = request.SerializeToString()
    monkeypatch.setattr(trace_ingestion.payload_storage, "retrieve", lambda _: payload)
    monkeypatch.setattr(trace_ingestion, "emit_span_ingestion_usage", mock.Mock())
    trace_ingestion.bulk_create_observation_span_task._original_func(
        "nested-attributes",
        str(organization.pk),
        str(user.pk),
        str(workspace.pk),
        "protobuf",
    )
    stored = ObservationSpan.no_workspace_objects.get(project=project, id=span_id.hex())
    expected = [{"query": TOKEN if redact else EMAIL, "note": EMAIL}]
    assert stored.span_attributes["turns"] == expected
    assert stored.eval_attributes["turns"] == expected


def _bulk_stored(project, field, value):
    """What bulk create stores in *field* of a span of *project* sent with
    *value*: the result of its own row scrubber."""
    row = {"project": project, field: value}
    scrub_pii_in_span_rows([row])
    return row[field]


# Each stored field the batch converter fills from the request: the span's
# top-level keys and attributes that carry a value for it, and that value as bulk
# create receives it in the field.
CONVERTED_FIELDS = [
    ("name", {"name": f"call for {EMAIL}"}, {}, f"call for {EMAIL}"),
    (
        "status_message",
        {"status_message": f"Failed for {EMAIL}"},
        {},
        f"Failed for {EMAIL}",
    ),
    ("metadata", {"metadata": {"contact": EMAIL}}, {}, {"contact": EMAIL}),
    ("model", {}, {"llm.model_name": f"model for {EMAIL}"}, f"model for {EMAIL}"),
    ("provider", {}, {"llm.system": f"vendor for {EMAIL}"}, f"vendor for {EMAIL}"),
    ("tags", {}, {"tag.tags": ["chat", f"owner {EMAIL}"]}, ["chat", f"owner {EMAIL}"]),
    ("input", {}, {"input.value": f"Contact {EMAIL}"}, f"Contact {EMAIL}"),
    ("output", {}, {"output.value": f"Reply to {EMAIL}"}, f"Reply to {EMAIL}"),
]


@pytest.mark.parametrize("redaction", [True, False])
@pytest.mark.parametrize("field,top,attrs,sent", CONVERTED_FIELDS)
def test_each_converted_field_is_stored_as_bulk_create_stores_it(
    organization, workspace, redaction, field, top, attrs, sent
):
    project = _project(organization, workspace, redaction=redaction)
    span = _batch_span(project, **attrs)
    span.update(top)

    (parsed,) = _converted([span], organization, workspace)

    expected = _bulk_stored(project, field, sent)
    assert parsed["observation_span"][field] == expected
    if redaction:
        assert EMAIL not in json.dumps(expected)
    else:
        assert expected == sent


@pytest.mark.parametrize("redaction", [True, False])
def test_the_metadata_attributes_are_tokens_only_when_redacting(
    organization, workspace, redaction
):
    """The span's metadata attribute, which the adapters copy to its metadata,
    and the resource's, which the parser copies there."""
    project = _project(organization, workspace, redaction=redaction)
    metadata = json.dumps({"contact": EMAIL})
    span = _batch_span(project, metadata=metadata)
    span["resource"]["attributes"]["metadata"] = metadata

    (parsed,) = _converted([span], organization, workspace)

    row = parsed["observation_span"]
    value = TOKEN if redaction else EMAIL
    assert row["metadata"] == {"contact": value}
    assert row["span_attributes"]["metadata"] == {"contact": value}
    stored = json.loads(row["resource_attributes"]["metadata"])
    assert stored == {"contact": value}


@pytest.mark.parametrize("redaction", [True, False])
def test_event_names_and_link_attributes_are_tokens_only_when_redacting(
    organization, workspace, redaction
):
    """As on the single-span path: every value of an event, and the content keys
    of a link's attributes, also nested in JSON text. Conversion stores JSON text
    of an object as the object."""
    project = _project(organization, workspace, redaction=redaction)
    span = _batch_span(project)
    span["events"] = [
        {
            "name": f"reply to {EMAIL}",
            "dropped_attributes_count": 0,
            "attributes": {"note": f"write to {EMAIL}"},
            "timestamp": None,
        }
    ]
    nested = {"query": f"Contact {EMAIL}", "note": f"turn of {EMAIL}"}
    span["links"] = [
        {
            "trace_id": uuid.uuid4().hex,
            "span_id": uuid.uuid4().hex[:16],
            "attributes": {"fi.agent.turn.id": json.dumps(nested)},
            "dropped_attributes_count": 0,
        }
    ]

    (parsed,) = _converted([span], organization, workspace)

    row = parsed["observation_span"]
    value = TOKEN if redaction else EMAIL
    assert row["span_events"] == [
        {
            "name": f"reply to {value}",
            "dropped_attributes_count": 0,
            "attributes": {"note": f"write to {value}"},
            "timestamp": None,
        }
    ]
    (link,) = row["span_attributes"]["fi.otel.links"]
    assert link["attributes"] == {
        "fi.agent.turn.id": {"query": f"Contact {value}", "note": f"turn of {EMAIL}"},
    }


@pytest.mark.parametrize("redaction", [True, False])
def test_the_end_user_id_and_metadata_are_tokens_only_when_redacting(
    organization, workspace, redaction
):
    """In the span's attributes and in the end user row written to the analytics
    store, whose id is derived from the stored user id."""
    project = _project(organization, workspace, redaction=redaction)
    span = _batch_span(project)
    span["attributes"]["user.id"] = f"user:{EMAIL}"
    span["attributes"]["user.metadata"] = json.dumps({"contact": EMAIL})

    parsed = _converted([span], organization, workspace)
    ids, rows = trace_ingestion._resolve_end_user_ids(parsed, str(organization.id))

    value = expected_id_token(project, EMAIL) if redaction else EMAIL
    user_id = f"user:{value}"
    metadata = {"contact": TOKEN if redaction else EMAIL}
    attributes = parsed[0]["observation_span"]["span_attributes"]
    assert attributes["user.id"] == user_id
    assert attributes["user.metadata"] == metadata
    (row,) = rows
    assert row.user_id == user_id
    assert json.loads(row.metadata) == metadata
    end_user_id = deterministic_end_user_id(
        project.id, str(organization.id), user_id, None
    )
    assert row.end_user_id == end_user_id
    assert list(ids.values()) == [end_user_id]


@pytest.fixture
def send_id_batch(organization, workspace, user, monkeypatch):
    def find(*, text, **kwargs):
        if text in CARD_IDS:
            hit = SimpleNamespace(entity_type="CREDIT_CARD", start=0, end=16, score=1)
            return [hit]
        return _find(text=text, **kwargs)

    pii_scrubber._analyzer.analyze.side_effect = find
    monkeypatch.setattr(trace_ingestion, "emit_span_ingestion_usage", mock.Mock())

    def send(*entries, parent=None, link=None, trace_ids=None, users=None, amend=None):
        request = ExportTraceServiceRequest()
        for project, raw in entries:
            resource = request.resource_spans.add()
            attrs = resource.resource.attributes
            attrs.add(key="project_name").value.string_value = project.name
            attrs.add(key="project_type").value.string_value = "observe"
            trace_id = (trace_ids or {}).get(raw, uuid.uuid5(project.pk, raw))
            span = resource.scope_spans.add().spans.add(
                trace_id=trace_id.bytes,
                span_id=bytes.fromhex(raw),
                name="span id check",
                start_time_unix_nano=1_700_000_000_000_000_000,
                end_time_unix_nano=1_700_000_001_000_000_000,
            )
            if amend is not None:
                amend(span)
            if users and raw in users:
                span.attributes.add(key="user.id").value.string_value = users[raw]
            if parent and raw in parent:
                span.parent_span_id = bytes.fromhex(parent[raw])
            if link and raw in link:
                span.links.add(
                    trace_id=trace_id.bytes, span_id=bytes.fromhex(link[raw])
                )
        payload = request.SerializeToString()
        monkeypatch.setattr(
            trace_ingestion.payload_storage, "retrieve", lambda _: payload
        )
        trace_ingestion.bulk_create_observation_span_task._original_func(
            "id-collision",
            str(organization.pk),
            str(user.pk),
            str(workspace.pk),
            "protobuf",
        )

    return send


@override_settings(ID_TOKEN_SECRET="")
def test_plain_id_collision_refuses_the_otlp_batch(
    organization, workspace, send_id_batch
):
    project = _project(organization, workspace, redaction=True)
    with capture_logs() as logs:
        send_id_batch((project, CARD_IDS[0]), (project, CARD_IDS[1]))
    assert_collision_logged(logs, project, *CARD_IDS, count=2)
    assert not ObservationSpan.all_objects.filter(project=project).exists()


@override_settings(ID_TOKEN_SECRET="")
def test_plain_id_changes_are_decided_per_project(
    organization, workspace, send_id_batch
):
    redacting = _project(organization, workspace, redaction=True)
    unchanged = _project(organization, workspace, redaction=False)
    raw = CARD_IDS[0]
    with capture_logs() as logs:
        send_id_batch((redacting, raw), (unchanged, raw))
    assert_collision_logged(logs, redacting, raw)
    assert not ObservationSpan.all_objects.filter(project=redacting).exists()
    assert ObservationSpan.all_objects.get(project=unchanged).pk == raw


@pytest.mark.parametrize("historical_row", [True, False])
@override_settings(ID_TOKEN_SECRET="")
def test_plain_admission_is_independent_of_other_organizations_rows(
    organization, workspace, user, send_id_batch, historical_row
):
    project = _project(organization, workspace, redaction=True)
    if historical_row:
        org = Organization.objects.create(name="Other batch org")
        ws = Workspace.no_workspace_objects.create(
            name="Other workspace", organization=org, created_by=user
        )
        other = _project(org, ws, redaction=False)
        old = Trace.objects.create(project=other)
        ObservationSpan.objects.create(
            id="<CREDIT_CARD>",
            project=other,
            trace=old,
            observation_type="llm",
            name="previous",
        )
    ordinary = "00f067aa0ba902b7"
    with capture_logs() as logs:
        send_id_batch((project, ordinary), (project, CARD_IDS[0]))
    assert_collision_logged(logs, project, *CARD_IDS, "<CREDIT_CARD>")
    assert ObservationSpan.all_objects.get(project=project).pk == ordinary
    if historical_row:
        assert ObservationSpan.all_objects.get(trace=old).name == "previous"


@override_settings(ID_TOKEN_SECRET="")
def test_ordinary_repeat_in_batch_with_changed_plain_id_keeps_ordinary_span(
    organization, workspace, send_id_batch
):
    project = _project(organization, workspace, redaction=True)
    ordinary = "00f067aa0ba902b7"
    send_id_batch((project, ordinary))
    with capture_logs() as logs:
        send_id_batch((project, ordinary), (project, CARD_IDS[0]))

    assert_collision_logged(logs, project, *CARD_IDS)
    stored = ObservationSpan.all_objects.get(project=project)
    assert stored.pk == ordinary
    assert stored.trace_id == uuid.uuid5(project.pk, ordinary)


@override_settings(ID_TOKEN_SECRET="")
def test_plain_parent_and_link_refusals_leave_unrelated_spans(
    organization, workspace, send_id_batch
):
    project = _project(organization, workspace, redaction=True)
    parent, child, linked, keep = (f"abcdef{i:010x}" for i in range(4))
    trace_id = uuid.uuid4()
    send_id_batch((project, parent), trace_ids={parent: trace_id})
    with capture_logs() as logs:
        send_id_batch(
            (project, child),
            (project, linked),
            (project, keep),
            parent={child: CARD_IDS[0]},
            link={linked: CARD_IDS[1]},
            trace_ids=dict.fromkeys([child, linked, keep], trace_id),
        )
    assert_collision_logged(logs, project, *CARD_IDS, count=2)
    stored = ObservationSpan.all_objects.filter(project=project)
    assert set(stored.values_list("pk", flat=True)) == {parent, keep}


@pytest.mark.parametrize("state", ["live", "deleted", "other_project"])
def test_only_live_spans_participate_in_keyed_collisions(
    organization, workspace, send_id_batch, state
):
    project = _project(organization, workspace, redaction=True)
    owner = (
        _project(organization, workspace, redaction=False)
        if state == "other_project"
        else project
    )
    trace = Trace.objects.create(project=owner, deleted=state == "deleted")
    keep = "00f067aa0ba902b7"
    with (
        mock.patch(
            "tracer.utils.create_otel_span._id_signer",
            return_value=lambda value: "a" * 12,
        ),
        capture_logs() as logs,
    ):
        send_id_batch(
            (project, CARD_IDS[0]),
            (project, CARD_IDS[1]),
            (project, keep),
            trace_ids={CARD_IDS[0]: trace.pk},
        )
    assert_collision_logged(logs, project, *CARD_IDS, count=2 if state == "live" else 0)
    stored = ObservationSpan.all_objects.filter(project=project)
    token = "<CREDIT_CARD:aaaaaaaaaaaa>"
    expected = {keep} if state == "live" else {keep, token}
    assert set(stored.values_list("pk", flat=True)) == expected
    assert not stored.filter(trace=trace).exists()


def test_keyed_changed_ids_use_one_sanitized_copy(
    organization, workspace, send_id_batch
):
    project = _project(organization, workspace, redaction=True)

    def amend(span):
        span.name = "meter\x00reading"
        span.attributes.add(key="measurement").value.double_value = float("nan")

    with mock.patch.object(
        trace_ingestion,
        "_bulk_create_with_copy",
        wraps=trace_ingestion._bulk_create_with_copy,
    ) as copy_rows:
        send_id_batch((project, CARD_IDS[0]), (project, CARD_IDS[1]), amend=amend)

    batches = [
        len(rows)
        for (model, rows), _ in copy_rows.call_args_list
        if model is ObservationSpan
    ]
    assert batches == [2]
    rows = ObservationSpan.all_objects.filter(project=project)
    assert {row.pk for row in rows} == {
        expected_id_token(project, raw, "CREDIT_CARD") for raw in CARD_IDS
    }
    for row in rows:
        assert row.name == "meterreading"
        assert row.span_attributes["measurement"] is None
        assert row.eval_attributes["measurement"] is None


@pytest.mark.parametrize("redaction", [True, False])
@pytest.mark.parametrize("direction", ["input", "output"])
@pytest.mark.parametrize("repeat", [False, True], ids=["copy", "orm"])
def test_a_root_span_with_a_nonfinite_double_is_kept_with_null(
    organization, workspace, send_id_batch, redaction, direction, repeat
):
    """A root span whose input or output is a double that is not finite is
    stored with null there, and so is its trace; the other side keeps its text.
    When a span of the batch is already stored, the spans are inserted through
    the ORM instead of COPY, with the same nulls. A project that redacts keeps
    the batch the same way."""
    project = _project(organization, workspace, redaction=redaction)
    other = "output" if direction == "input" else "input"
    earlier, sent = "00f067aa0ba902b7", "00f067aa0ba902b8"

    def amend(span):
        attributes = span.attributes
        attributes.add(key=f"{direction}.value").value.double_value = float("nan")
        attributes.add(key=f"{other}.value").value.string_value = "plain text"
        attributes.add(key="measurement").value.double_value = float("inf")

    if repeat:
        send_id_batch((project, earlier))
    with capture_logs() as logs:
        send_id_batch((project, earlier), (project, sent), amend=amend)

    fallback = "observation_span_copy_pk_violation_falling_back"
    assert any(entry["event"] == fallback for entry in logs) is repeat
    span = ObservationSpan.all_objects.get(project=project, pk=sent)
    trace = Trace.all_objects.get(pk=uuid.uuid5(project.pk, sent))
    for row in (span, trace):
        assert getattr(row, direction) is None
        assert getattr(row, other) == "plain text"
    assert span.span_attributes["measurement"] is None
    assert span.eval_attributes["measurement"] is None


@pytest.mark.parametrize("repeat", [False, True], ids=["copy", "orm"])
def test_a_nonfinite_double_input_and_output_are_stored_as_json_null(
    organization, workspace, send_id_batch, repeat
):
    """A root span whose input and output are doubles that are not finite
    stores JSON null in both columns, not SQL NULL, and so does its trace,
    through COPY and through the ORM."""
    project = _project(organization, workspace, redaction=False)
    earlier, sent = "00f067aa0ba902b7", "00f067aa0ba902b8"

    def amend(span):
        attributes = span.attributes
        attributes.add(key="input.value").value.double_value = float("nan")
        attributes.add(key="output.value").value.double_value = float("-inf")

    if repeat:
        send_id_batch((project, earlier))
    with capture_logs() as logs:
        send_id_batch((project, earlier), (project, sent), amend=amend)

    fallback = "observation_span_copy_pk_violation_falling_back"
    assert any(entry["event"] == fallback for entry in logs) is repeat
    stored = (
        ObservationSpan.all_objects.filter(project=project, pk=sent),
        Trace.all_objects.filter(pk=uuid.uuid5(project.pk, sent)),
    )
    for rows in stored:
        for column in ("input", "output"):
            # SQL NULL matches isnull; JSON null does not, and reads as None.
            assert rows.filter(**{f"{column}__isnull": False}).exists(), column
            assert getattr(rows.get(), column) is None, column


def test_a_failed_duplicate_skipping_insert_still_stores_json_null(
    organization, workspace, send_id_batch
):
    """When a span of the batch is already stored and the duplicate-skipping
    insert then fails on another span, the spans are written one chunk at a
    time, and a root span whose input and output are doubles that are not
    finite still stores JSON null in both columns, not SQL NULL."""
    project = _project(organization, workspace, redaction=False)
    earlier, sent, nul = "00f067aa0ba902b7", "00f067aa0ba902b8", "00f067aa0ba902b9"

    def amend(span):
        attributes = span.attributes
        attributes.add(key="input.value").value.double_value = float("nan")
        attributes.add(key="output.value").value.double_value = float("-inf")
        if span.span_id == bytes.fromhex(nul):
            # The ORM insert refuses a NUL byte, which COPY strips.
            span.name = "meter\x00reading"

    isolate = mock.patch.object(
        trace_ingestion,
        "_insert_spans_with_row_isolation",
        wraps=trace_ingestion._insert_spans_with_row_isolation,
    )
    send_id_batch((project, earlier))
    with capture_logs() as logs, isolate as isolated:
        send_id_batch((project, earlier), (project, sent), (project, nul), amend=amend)

    events = [entry["event"] for entry in logs]
    assert "observation_span_copy_pk_violation_falling_back" in events
    assert isolated.call_count == 1
    assert "observation_span_dropped_unwritable_row" not in events
    stored = ObservationSpan.all_objects.filter(project=project)
    assert set(stored.values_list("pk", flat=True)) == {earlier, sent, nul}
    assert stored.get(pk=nul).name == "meterreading"
    for raw in (sent, nul):
        rows = stored.filter(pk=raw)
        for column in ("input", "output"):
            # SQL NULL matches isnull; JSON null does not, and reads as None.
            assert rows.filter(**{f"{column}__isnull": False}).exists(), raw
            assert getattr(rows.get(), column) is None, raw


@pytest.mark.parametrize("repeat", [False, True], ids=["copy", "orm"])
def test_a_langfuse_object_with_a_nonfinite_double_is_stored_as_an_object(
    organization, workspace, send_id_batch, repeat
):
    """A Langfuse root span whose input and output are objects with a double
    that is not finite in them stores each as that object with null there, and
    so does its trace, through COPY and through the ORM."""
    project = _project(organization, workspace, redaction=False)
    earlier, sent = "00f067aa0ba902b7", "00f067aa0ba902b8"

    def amend(span):
        attributes = span.attributes
        attributes.add(key="langfuse.observation.type").value.string_value = "span"
        for direction in ("input", "output"):
            key = f"langfuse.observation.{direction}"
            entries = attributes.add(key=key).value.kvlist_value.values
            entries.add(key="a").value.double_value = 1.0
            entries.add(key="b").value.double_value = float("nan")

    if repeat:
        send_id_batch((project, earlier))
    with capture_logs() as logs:
        send_id_batch((project, earlier), (project, sent), amend=amend)

    fallback = "observation_span_copy_pk_violation_falling_back"
    assert any(entry["event"] == fallback for entry in logs) is repeat
    span = ObservationSpan.all_objects.get(project=project, pk=sent)
    trace = Trace.all_objects.get(pk=uuid.uuid5(project.pk, sent))
    for row in (span, trace):
        assert row.input == {"a": 1.0, "b": None}
        assert row.output == {"a": 1.0, "b": None}


def test_the_end_user_row_gets_null_for_nonfinite_doubles(organization, workspace):
    """The end user row written to the analytics store has null for a double
    that is not finite in the span's user metadata. The user id hash is an
    identifier: sent as such a double, it keeps its text "NaN"."""
    project = _project(organization, workspace, redaction=False)
    span = _batch_span(project)
    span["attributes"].update(
        {
            "user.id": "customer-42",
            "user.metadata": {"score": float("inf"), "tier": "gold"},
            **trace_ingestion._convert_span_attributes(
                [{"key": "user.id.hash", "value": {"double_value": "NaN"}}]
            ),
        }
    )

    parsed = _converted([span], organization, workspace)
    _ids, rows = trace_ingestion._resolve_end_user_ids(parsed, str(organization.id))

    (row,) = rows
    assert row.user_id == "customer-42"
    assert row.user_id_hash == "NaN"
    assert row.metadata == {"score": None, "tier": "gold"}


def test_a_nonfinite_double_user_id_derives_the_end_user_from_its_text(
    organization, workspace, send_id_batch
):
    """A user id sent as the double NaN keeps its text "NaN", so the stored
    span links the end user whose id is derived from that text, and the end
    user row is written with that text."""
    project = _project(organization, workspace, redaction=False)
    sent = "abcdef0000000001"

    def amend(span):
        span.attributes.add(key="user.id").value.double_value = float("nan")

    with mock.patch.object(
        trace_ingestion, "CuratedEndUser", wraps=trace_ingestion.CuratedEndUser
    ) as curated:
        send_id_batch((project, sent), amend=amend)

    org_id = str(organization.id)
    expected = deterministic_end_user_id(project.id, org_id, "NaN", None)
    stored = ObservationSpan.all_objects.get(project=project, pk=sent)
    assert stored.span_attributes["user.id"] == "NaN"
    assert stored.end_user_id == expected
    row = curated.call_args.kwargs
    assert row["user_id"] == "NaN"
    assert row["end_user_id"] == expected


# The spans of one batch, by span id, each with the attributes named sent as
# the double NaN: the span kind under each of its names (the second span is
# one no adapter reads), the operation name, the provider name, and the
# Langfuse observation type and model name.
NONFINITE_TEXT_SPANS = {
    "00f067aa0ba90201": ("fi.span.kind",),
    "00f067aa0ba90202": ("llm.request.type",),
    "00f067aa0ba90203": ("openinference.span.kind",),
    "00f067aa0ba90204": ("gen_ai.span.kind", "gen_ai.system"),
    "00f067aa0ba90205": ("gen_ai.operation.name", "gen_ai.provider.name"),
    "00f067aa0ba90206": (
        "traceloop.span.kind",
        "gen_ai.operation.name",
        "llm.request.type",
        "gen_ai.system",
    ),
    "00f067aa0ba90207": (
        "langfuse.observation.type",
        "langfuse.observation.model.name",
    ),
}


@pytest.mark.parametrize("redaction", [True, False])
def test_text_attributes_sent_as_nonfinite_doubles_keep_the_batch(
    organization, workspace, send_id_batch, redaction
):
    """A span whose span kind, operation name, provider name, or Langfuse
    observation type or model name is a double that is not finite is stored,
    and so is every other span of its batch: the code that reads these as text
    reads such a value as no text."""
    project = _project(organization, workspace, redaction=redaction)

    def amend(span):
        for key in NONFINITE_TEXT_SPANS[span.span_id.hex()]:
            span.attributes.add(key=key).value.double_value = float("nan")

    entries = [(project, raw) for raw in NONFINITE_TEXT_SPANS]
    send_id_batch(*entries, amend=amend)

    stored = ObservationSpan.all_objects.filter(project=project)
    assert set(stored.values_list("pk", flat=True)) == set(NONFINITE_TEXT_SPANS)
    usage = trace_ingestion.emit_span_ingestion_usage.call_args.kwargs
    assert usage["num_spans"] == len(NONFINITE_TEXT_SPANS)


def test_repeated_changed_id_is_stored_and_counted_once(
    organization, workspace, send_id_batch
):
    project = _project(organization, workspace, redaction=True)
    entry = (project, CARD_IDS[0])
    with capture_logs() as logs:
        send_id_batch(entry, entry)
    assert_collision_logged(logs, project, *CARD_IDS, count=0)
    span = ObservationSpan.all_objects.get(project=project)
    assert span.pk == expected_id_token(project, entry[1], "CREDIT_CARD")
    assert trace_ingestion.emit_span_ingestion_usage.call_args.kwargs["num_spans"] == 1


def test_changed_pk_conflict_counts_only_the_refused_span(
    organization, workspace, send_id_batch
):
    project = _project(organization, workspace, redaction=True)
    keep = "00f067aa0ba902b7"
    send_id_batch((project, CARD_IDS[0]))
    first = ObservationSpan.all_objects.get(project=project)
    with capture_logs() as logs:
        send_id_batch(
            (project, CARD_IDS[0]),
            (project, CARD_IDS[1]),
            (project, keep),
            trace_ids={CARD_IDS[0]: uuid.uuid4()},
        )
    assert_collision_logged(logs, project, *CARD_IDS, first.pk)
    spans = ObservationSpan.all_objects.filter(project=project)
    second = expected_id_token(project, CARD_IDS[1], "CREDIT_CARD")
    assert set(spans.values_list("pk", flat=True)) == {keep, first.pk, second}


def test_keyed_resend_same_trace_is_not_counted_as_collision(
    organization, workspace, send_id_batch
):
    project = _project(organization, workspace, redaction=True)
    keep = "00f067aa0ba902b7"
    send_id_batch((project, CARD_IDS[0]))
    first = ObservationSpan.all_objects.get(project=project)
    with capture_logs() as logs:
        send_id_batch((project, CARD_IDS[0]), (project, CARD_IDS[1]), (project, keep))
    assert_collision_logged(logs, project, *CARD_IDS, first.pk, count=0)
    spans = ObservationSpan.all_objects.filter(project=project)
    second = expected_id_token(project, CARD_IDS[1], "CREDIT_CARD")
    assert set(spans.values_list("pk", flat=True)) == {keep, first.pk, second}
    assert ObservationSpan.all_objects.get(pk=first.pk).trace_id == first.trace_id
    assert trace_ingestion.emit_span_ingestion_usage.call_args.kwargs["num_spans"] == 2


@pytest.mark.parametrize("secret", ["", TEST_ID_TOKEN_SECRET], ids=["plain", "keyed"])
def test_batch_user_id_uses_the_configured_token(
    organization, workspace, send_id_batch, secret
):
    project = _project(organization, workspace, redaction=True)
    ordinary = "abcdef0000000001"
    with (
        override_settings(ID_TOKEN_SECRET=secret),
        mock.patch.object(
            trace_ingestion, "CuratedEndUser", wraps=trace_ingestion.CuratedEndUser
        ) as curated,
    ):
        send_id_batch((project, ordinary), users={ordinary: EMAIL})
    token = expected_id_token(project, EMAIL) if secret else TOKEN
    stored = ObservationSpan.all_objects.get(project=project)
    assert stored.span_attributes["user.id"] == token
    assert stored.eval_attributes["user.id"] == token
    if not secret:
        # Every user's id becomes the same plain token: no end user is kept.
        curated.assert_not_called()
        assert stored.end_user_id is None
        return
    row = curated.call_args.kwargs
    assert row["user_id"] == token
    identity = deterministic_end_user_id(project.pk, organization.pk, token, None)
    assert stored.end_user_id == row["end_user_id"] == identity


def _end_user_drops(logs, project, count):
    """Assert the log holds *count* end user drops of *project*, each naming
    only the project and the reason."""
    drops = [entry for entry in logs if entry["event"] == "span_end_user_dropped"]
    assert (
        drops
        == [
            {
                "event": "span_end_user_dropped",
                "log_level": "warning",
                "project_id": str(project.pk),
                "reason": "end_user_id_redacted",
            }
        ]
        * count
    )


@pytest.mark.parametrize("secret", ["", TEST_ID_TOKEN_SECRET], ids=["plain", "keyed"])
def test_batch_redacted_user_ids_keep_end_users_only_with_a_key(
    organization, workspace, send_id_batch, secret
):
    """Two users whose ids redaction changes. Without a key both become the same
    plain token, so neither span keeps an end user and no end user row is
    written; with a key each span keeps its own end user."""
    project = _project(organization, workspace, redaction=True)
    first, second = "abcdef0000000001", "abcdef0000000002"
    with (
        override_settings(ID_TOKEN_SECRET=secret),
        mock.patch.object(
            trace_ingestion, "CuratedEndUser", wraps=trace_ingestion.CuratedEndUser
        ) as curated,
        capture_logs() as logs,
    ):
        send_id_batch(
            (project, first),
            (project, second),
            users={first: EMAIL, second: EMAIL_2},
        )

    stored = list(ObservationSpan.all_objects.filter(project=project))
    assert len(stored) == 2
    if not secret:
        curated.assert_not_called()
        assert [span.end_user_id for span in stored] == [None, None]
        assert [span.span_attributes["user.id"] for span in stored] == [TOKEN] * 2
        _end_user_drops(logs, project, 2)
        return
    identities = {
        deterministic_end_user_id(
            project.pk, organization.pk, expected_id_token(project, email), None
        )
        for email in (EMAIL, EMAIL_2)
    }
    assert len(identities) == 2
    assert {span.end_user_id for span in stored} == identities
    assert {call.kwargs["end_user_id"] for call in curated.call_args_list} == (
        identities
    )
    _end_user_drops(logs, project, 0)


@override_settings(ID_TOKEN_SECRET="")
def test_batch_plain_user_id_left_as_sent_keeps_its_end_user(
    organization, workspace, send_id_batch
):
    project = _project(organization, workspace, redaction=True)
    ordinary = "abcdef0000000001"
    with (
        mock.patch.object(
            trace_ingestion, "CuratedEndUser", wraps=trace_ingestion.CuratedEndUser
        ) as curated,
        capture_logs() as logs,
    ):
        send_id_batch((project, ordinary), users={ordinary: "customer-42"})

    stored = ObservationSpan.all_objects.get(project=project)
    assert stored.span_attributes["user.id"] == "customer-42"
    identity = deterministic_end_user_id(
        project.pk, organization.pk, "customer-42", None
    )
    assert stored.end_user_id == curated.call_args.kwargs["end_user_id"] == identity
    _end_user_drops(logs, project, 0)


@override_settings(ID_TOKEN_SECRET="")
def test_batch_plain_redacted_user_id_hash_keeps_no_end_user(
    organization, workspace, send_id_batch
):
    """The hash is an end user id too: a span whose user.id is left as sent, but
    whose hash redaction changed, keeps no end user without a key."""
    project = _project(organization, workspace, redaction=True)
    ordinary = "abcdef0000000001"
    users = {ordinary: "customer-42"}

    def amend(span):
        span.attributes.add(key="user.id.hash").value.string_value = f"hash:{EMAIL}"

    with (
        mock.patch.object(
            trace_ingestion, "CuratedEndUser", wraps=trace_ingestion.CuratedEndUser
        ) as curated,
        capture_logs() as logs,
    ):
        send_id_batch((project, ordinary), users=users, amend=amend)

    stored = ObservationSpan.all_objects.get(project=project)
    assert stored.span_attributes["user.id"] == "customer-42"
    assert stored.span_attributes["user.id.hash"] == f"hash:{TOKEN}"
    assert stored.end_user_id is None
    curated.assert_not_called()
    _end_user_drops(logs, project, 1)


@override_settings(ID_TOKEN_SECRET="")
def test_batch_nonfinite_double_user_id_hash_keeps_its_end_user(
    organization, workspace, send_id_batch
):
    """A user id hash sent as the double NaN keeps its text "NaN", which
    redaction leaves as sent: the span keeps its end user, and the end user row
    is written with that hash."""
    project = _project(organization, workspace, redaction=True)
    ordinary = "abcdef0000000001"
    users = {ordinary: "customer-42"}

    def amend(span):
        span.attributes.add(key="user.id.hash").value.double_value = float("nan")

    with (
        mock.patch.object(
            trace_ingestion, "CuratedEndUser", wraps=trace_ingestion.CuratedEndUser
        ) as curated,
        capture_logs() as logs,
    ):
        send_id_batch((project, ordinary), users=users, amend=amend)

    stored = ObservationSpan.all_objects.get(project=project)
    assert stored.span_attributes["user.id"] == "customer-42"
    assert stored.span_attributes["user.id.hash"] == "NaN"
    identity = deterministic_end_user_id(
        project.pk, organization.pk, "customer-42", None
    )
    assert stored.end_user_id == curated.call_args.kwargs["end_user_id"] == identity
    assert curated.call_args.kwargs["user_id_hash"] == "NaN"
    _end_user_drops(logs, project, 0)


def test_end_users_stay_one_per_user_when_redacting(organization, workspace):
    """The users list groups spans by the end user id: the same user keeps one id
    and two users keep two."""
    project = _project(organization, workspace, redaction=True)
    spans = [_batch_span(project) for _ in range(3)]
    for span, user_id in zip(spans, (EMAIL, EMAIL, EMAIL_2), strict=True):
        span["attributes"]["user.id"] = user_id

    parsed = _converted(spans, organization, workspace)
    ids, rows = trace_ingestion._resolve_end_user_ids(parsed, str(organization.id))

    assert sorted(row.user_id for row in rows) == sorted(
        [expected_id_token(project, EMAIL), expected_id_token(project, EMAIL_2)]
    )
    assert len(set(ids.values())) == 2


# Each column conversion fills from an attribute, that attribute, and the value
# sent in it.
COLUMN_SOURCES = [
    ("model", "llm.model_name", f"model for {EMAIL}"),
    ("provider", "llm.system", f"vendor for {EMAIL}"),
    ("operation_name", "gen_ai.operation.name", f"chat for {EMAIL}"),
    ("model_parameters", "gen_ai.request.parameters", {"user": EMAIL}),
    ("tags", "tag.tags", ["chat", f"owner {EMAIL}"]),
]


@pytest.mark.parametrize("redaction", [True, False])
def test_each_column_and_the_attribute_it_is_read_from_agree(
    organization, workspace, redaction
):
    """A redacting project stores the same token in both, so no copy of the
    value is left in the attributes; another project stores the value in both."""
    project = _project(organization, workspace, redaction=redaction)
    span = _batch_span(project, **{key: sent for _column, key, sent in COLUMN_SOURCES})

    (parsed,) = _converted([span], organization, workspace)

    row = parsed["observation_span"]
    for column, key, sent in COLUMN_SOURCES:
        assert row["span_attributes"][key] == row[column], column
        assert row["eval_attributes"][key] == row[column], column
        if redaction:
            assert EMAIL not in json.dumps(row[column]), column
        else:
            assert row[column] == sent, column


# Each column filled from an attribute, that attribute, and the column's length.
LONG_COLUMN_SOURCES = [
    ("model", "llm.model_name", 255),
    ("provider", "llm.system", 255),
    ("operation_name", "gen_ai.operation.name", 100),
]
# Sent in such an attribute: longer than any of those columns.
LONG_TEXT = f"{EMAIL} " + "m" * 300


@pytest.mark.parametrize("column,key,length", LONG_COLUMN_SOURCES)
def test_a_redacted_column_value_longer_than_its_column_is_cut(
    organization, workspace, column, key, length
):
    """The attribute scrub already put the token in, so the scrub after
    conversion changes nothing; the column is still cut to its length, so the
    span can be stored. The attribute keeps the whole redacted text."""
    project = _project(organization, workspace, redaction=True)
    span = _batch_span(project, **{key: LONG_TEXT})

    (parsed,) = _converted([span], organization, workspace)

    row = parsed["observation_span"]
    redacted = LONG_TEXT.replace(EMAIL, TOKEN)
    assert row[column] == redacted[:length]
    assert row["span_attributes"][key] == redacted
    assert row["eval_attributes"][key] == redacted


# The attributes the Langfuse SDK sends a generation's model name and request
# parameters in; ``user`` is the request parameter that names the end user.
LANGFUSE_MODEL_ATTRIBUTES = {
    "langfuse.observation.type": "generation",
    "langfuse.observation.model.name": f"gpt-4o {EMAIL}",
    "langfuse.observation.model.parameters": json.dumps(
        {"user": EMAIL, "temperature": 0.2}
    ),
}


def _as_object(value):
    """*value*, or the object it is the JSON text of."""
    return json.loads(value) if isinstance(value, str) else value


@pytest.mark.parametrize("redaction", [True, False])
def test_the_langfuse_adapter_copies_and_columns_agree(
    organization, workspace, redaction
):
    """The Langfuse adapter moves the SDK's model name and request parameters to
    ``llm.model_name`` and ``llm.invocation_parameters`` and guesses the provider
    from the name; the model and provider columns are read from those copies. A
    redacting project stores the same token in each column and copy, and keeps no
    ``langfuse.*`` source attribute; another stores the value sent."""
    project = _project(organization, workspace, redaction=redaction)
    span = _batch_span(project, **LANGFUSE_MODEL_ATTRIBUTES)

    (parsed,) = _converted([span], organization, workspace)

    row = parsed["observation_span"]
    value = TOKEN if redaction else EMAIL
    assert row["model"] == f"gpt-4o {value}"
    assert row["provider"] == "openai"
    for attributes in (row["span_attributes"], row["eval_attributes"]):
        assert not any(key.startswith("langfuse.") for key in attributes)
        assert attributes["llm.model_name"] == row["model"]
        assert attributes["llm.provider"] == row["provider"]
        parameters = _as_object(attributes["llm.invocation_parameters"])
        assert parameters == {"user": value, "temperature": 0.2}
    if redaction:
        stored = [row["span_attributes"], row["eval_attributes"], row["model"]]
        assert EMAIL not in json.dumps(stored, default=str)


@pytest.mark.parametrize("shared", [True, False], ids=["one-dict", "two-dicts"])
def test_column_sources_conversion_writes_are_scrubbed_after_it(shared):
    """A key a column is read from that conversion writes after the attribute
    scrub, as an adapter does, is scrubbed whole after conversion too, in the
    attributes and in their legacy copy; other keys are kept."""
    attributes = {
        "llm.model_name": f"gpt-4o {EMAIL}",
        "llm.invocation_parameters": {"user": EMAIL, "temperature": 0.2},
        "langfuse.observation.model.name": f"gpt-4o {EMAIL}",
        "app.note": "kept",
    }
    row = {
        "project": SimpleNamespace(pk="project-a"),
        "model": f"gpt-4o {EMAIL}",
        "span_attributes": attributes,
        "eval_attributes": attributes if shared else dict(attributes),
    }

    scrub_converted_otel_span({"observation_span": row})

    expected = {
        "llm.model_name": f"gpt-4o {TOKEN}",
        "llm.invocation_parameters": {"user": TOKEN, "temperature": 0.2},
        "langfuse.observation.model.name": f"gpt-4o {TOKEN}",
        "app.note": "kept",
    }
    assert row["span_attributes"] == expected
    assert row["eval_attributes"] == expected
    assert row["span_attributes"]["llm.model_name"] == row["model"]
    assert (row["eval_attributes"] is row["span_attributes"]) is shared


# A card number that passes the checksum, written in decimal digits only, which
# are hex digits too.
CARD_DIGITS = "4111111111111111"


def _find_card_too(*, text, **_kwargs):
    """``_find``, and ``CARD_DIGITS`` as a card number wherever it occurs."""
    cards = [
        SimpleNamespace(
            entity_type="CREDIT_CARD", start=hit.start(), end=hit.end(), score=1
        )
        for hit in re.finditer(CARD_DIGITS, text)
    ]
    return _find(text=text) + cards


@pytest.mark.parametrize(
    "span_id,parent_id,kept",
    [
        ("00f067aa0ba902b7", "4bf92f3577b34da6", True),
        (f"{CARD_DIGITS}00f067aa0ba902b7", "00f067aa0ba902b7", True),
        (CARD_DIGITS, "00f067aa0ba902b7", False),
        (CARD_DIGITS * 2, "00f067aa0ba902b7", False),
        (f"span:{EMAIL}", f"parent:{EMAIL}", False),
    ],
    ids=[
        "16-hex-digits",
        "32-hex-digits-holding-a-card-number",
        "16-decimal-digits",
        "32-decimal-digits",
        "not-hex",
    ],
)
def test_the_single_span_and_batch_paths_store_the_same_ids(
    organization, workspace, span_id, parent_id, kept
):
    """An id written as OTel writes one, with a letter among its hex digits, is
    stored as sent on both paths, even where the analyser reads a card number in
    its digits. An id of decimal digits only could be a card number, so it is
    scanned; it and any other id get the project's keyed tokens on both. The
    trace id is stored as sent on both."""
    pii_scrubber._analyzer.analyze.side_effect = _find_card_too
    project = _project(organization, workspace, redaction=True)
    span = _batch_span(project)
    span.update({"span_id": span_id, "parent_id": parent_id})
    single = copy.deepcopy(span)

    (parsed,) = _converted([span], organization, workspace)
    stored = create_single_otel_span(
        single, str(organization.id), None, str(workspace.id)
    )
    stored.refresh_from_db()

    batch = parsed["observation_span"]
    assert stored.id == batch["id"]
    assert stored.parent_span_id == batch["parent_span_id"]
    if kept:
        assert (batch["id"], batch["parent_span_id"]) == (span_id, parent_id)
    elif span_id.isdigit():
        assert re.fullmatch(r"(<CREDIT_CARD:[0-9a-f]{12}>)+", batch["id"])
        assert batch["parent_span_id"] == parent_id
    else:
        assert batch["id"] == f"span:{expected_id_token(project, EMAIL)}"
        assert batch["parent_span_id"] == f"parent:{expected_id_token(project, EMAIL)}"
    assert batch["trace_id"] == span["trace_id"]
    assert stored.trace_id == uuid.UUID(span["trace_id"])


# A span id written as OTel writes one, with a letter among its hex digits.
HEX_SPAN_ID = "00f067aa0ba902b7"
# Stored fields of a converted span that can hold a copy of an id.
ID_COPY_FIELDS = (
    "id",
    "parent_span_id",
    "span_attributes",
    "eval_attributes",
    "resource_attributes",
    "span_events",
)


def _bare_link(trace_id, span_id):
    """A link, as the request parser returns it, to *span_id* in *trace_id*."""
    return {
        "trace_id": trace_id,
        "span_id": span_id,
        "attributes": {},
        "dropped_attributes_count": 0,
    }


@pytest.mark.parametrize("redaction", [True, False])
def test_a_link_names_a_span_of_decimal_digits_by_the_id_it_is_stored_under(
    organization, workspace, redaction
):
    """As on the single-span path: a span id of decimal digits only becomes the
    project's keyed token in a redacting project, and a link to that span from
    another span of the batch holds the same token, so the digits are stored
    nowhere else. A link's trace id is kept as sent, as the span's trace id is,
    even one of decimal digits holding a card number. A linked id written as
    OTel writes one is kept. Another project stores every id as sent."""
    pii_scrubber._analyzer.analyze.side_effect = _find_card_too
    project = _project(organization, workspace, redaction=redaction)
    target = _batch_span(project)
    target["span_id"] = CARD_DIGITS
    source = _batch_span(project)
    source["links"] = [
        _bare_link(target["trace_id"], CARD_DIGITS),
        _bare_link(uuid.uuid4().hex, HEX_SPAN_ID),
        _bare_link(CARD_DIGITS * 2, HEX_SPAN_ID),
    ]

    linked, linking = _converted([target, source], organization, workspace)

    target_row = linked["observation_span"]
    row = linking["observation_span"]
    links = row["span_attributes"]["fi.otel.links"]
    assert row["eval_attributes"]["fi.otel.links"] == links
    to_target, to_hex, in_decimal_trace = links
    assert to_target["span_id"] == target_row["id"]
    assert to_target["trace_id"] == target["trace_id"]
    assert to_hex["span_id"] == HEX_SPAN_ID
    assert in_decimal_trace["span_id"] == HEX_SPAN_ID
    assert in_decimal_trace["trace_id"] == CARD_DIGITS * 2
    if redaction:
        assert re.fullmatch(r"<CREDIT_CARD:[0-9a-f]{12}>", target_row["id"])
        stored = [
            {field: stored_row.get(field) for field in ID_COPY_FIELDS}
            for stored_row in (target_row, row)
        ]
        # The kept trace id is the one copy of the digits.
        text = json.dumps(stored, default=str).replace(CARD_DIGITS * 2, "")
        assert CARD_DIGITS not in text
    else:
        assert target_row["id"] == CARD_DIGITS


def test_the_batch_scans_identical_text_of_a_project_once(organization, workspace):
    """The whole-value scrubs after the attribute scrub (the name, and the
    columns conversion fills) take the batch's results by project, so identical
    text in several spans is scanned once."""
    project = _project(organization, workspace, redaction=True)
    spans = [
        _batch_span(project, **{"llm.model_name": f"model for {EMAIL}"})
        for _ in range(3)
    ]
    for span in spans:
        span["name"] = f"call for {EMAIL}"

    parsed = _converted(spans, organization, workspace)

    scanned = pii_scrubber.scrub_pii_in_string.call_args_list
    scans = Counter(call.args[0] for call in scanned)
    assert scans[f"call for {EMAIL}"] == 1
    assert scans[f"model for {TOKEN}"] == 1
    assert all(count == 1 for count in scans.values()), scans
    for result in parsed:
        assert result["observation_span"]["name"] == f"call for {TOKEN}"
        assert result["observation_span"]["model"] == f"model for {TOKEN}"


def test_langfuse_skill_key_with_nonfinite_double_is_stored_as_null(
    organization, workspace, send_id_batch
):
    """A Langfuse span carrying a non-finite double in a skill key keeps the
    batch and stores null for that key while retaining sibling skill keys."""
    project = _project(organization, workspace, redaction=False)
    sent = "00f067aa0ba90301"

    def amend(span):
        attrs = span.attributes
        attrs.add(key="langfuse.observation.type").value.string_value = "span"
        attrs.add(key="langfuse.trace.id").value.string_value = "trace-a"
        attrs.add(key="langfuse.skill.score").value.double_value = float("nan")
        avail = attrs.add(key="langfuse.observation.skills_available").value
        avail.double_value = float("inf")

    send_id_batch((project, sent), amend=amend)

    stored = ObservationSpan.all_objects.get(project=project, pk=sent)
    assert stored.span_attributes["fi.external.langfuse.skills_status"] == "retained"
    assert stored.span_attributes["fi.external.langfuse.skills"] == {
        "langfuse.trace.id": "trace-a",
        "langfuse.skill.score": None,
        "langfuse.observation.skills_available": None,
    }


def test_json_batch_with_bare_nan_and_overflowing_identifier_keeps_all_spans(
    organization, workspace, user, monkeypatch
):
    """A JSON batch carrying bare NaN outside an OTLP double and an overflowing
    1e999 identifier keeps every span, stores null for non-identifier bare NaN,
    and stores canonical 'Infinity' (not 'inf') for the identifier."""
    project = _project(organization, workspace, redaction=False)
    before_id = "00f067aa0ba90311"
    bad_id = "00f067aa0ba90312"
    after_id = "00f067aa0ba90313"
    t_before = uuid.uuid5(project.pk, before_id).hex
    t_bad = uuid.uuid5(project.pk, bad_id).hex
    t_after = uuid.uuid5(project.pk, after_id).hex
    payload = (
        '{"resource_spans": [{"resource": {"attributes": ['
        f'{{"key": "project_name", "value": {{"string_value": "{project.name}"}}}}, '
        '{"key": "project_type", "value": {"string_value": "observe"}}'
        ']}, "scope_spans": [{"spans": ['
        f'{{"trace_id": "{t_before}", "span_id": "{before_id}", "name": "before", '
        '"start_time_unix_nano": 1700000000000000000, '
        '"end_time_unix_nano": 1700000001000000000, '
        '"attributes": [{"key": "note", "value": {"string_value": "ok"}}]}, '
        f'{{"trace_id": "{t_bad}", "span_id": "{bad_id}", "name": "middle", '
        '"start_time_unix_nano": 1700000000000000000, '
        '"end_time_unix_nano": 1700000001000000000, '
        '"attributes": ['
        '{"key": "bare_string", "value": {"string_value": NaN}}, '
        '{"key": "bare_direct", "value": NaN}, '
        '{"key": "input.value", "value": {"string_value": NaN}}, '
        '{"key": "user.id", "value": {"double_value": 1e999}}'
        "]}, "
        f'{{"trace_id": "{t_after}", "span_id": "{after_id}", "name": "after", '
        '"start_time_unix_nano": 1700000000000000000, '
        '"end_time_unix_nano": 1700000001000000000, '
        '"attributes": [{"key": "note", "value": {"string_value": "ok"}}]}'
        "]}]}]}"
    ).encode()

    monkeypatch.setattr(trace_ingestion.payload_storage, "retrieve", lambda _: payload)
    monkeypatch.setattr(trace_ingestion, "emit_span_ingestion_usage", mock.Mock())
    trace_ingestion.bulk_create_observation_span_task._original_func(
        "json-bare-nan",
        str(organization.pk),
        str(user.pk),
        str(workspace.pk),
        "json",
    )

    stored = ObservationSpan.all_objects.filter(project=project)
    assert set(stored.values_list("pk", flat=True)) == {before_id, bad_id, after_id}
    middle = stored.get(pk=bad_id)
    assert middle.span_attributes["bare_string"] is None
    assert middle.span_attributes["bare_direct"] is None
    assert stored.filter(pk=bad_id, input__isnull=False).exists()
    assert middle.input is None
    assert middle.span_attributes["user.id"] == "Infinity"
    expected_eu = deterministic_end_user_id(
        project.id, str(organization.id), "Infinity", None
    )
    assert middle.end_user_id == expected_eu


def test_nonfinite_adapter_token_counts_keep_every_span_in_batch(
    organization, workspace, send_id_batch
):
    """Non-finite token counts in OTel GenAI, OpenLLMetry and Langfuse spans
    drop only the non-finite count field and keep every span in the batch."""
    project = _project(organization, workspace, redaction=False)
    otel_id = "00f067aa0ba90321"
    llmetry_id = "00f067aa0ba90322"
    langfuse_id = "00f067aa0ba90323"
    sibling_id = "00f067aa0ba90324"

    def amend(span):
        sid = span.span_id.hex()
        attrs = span.attributes
        if sid == otel_id:
            attrs.add(key="gen_ai.operation.name").value.string_value = "chat"
            attrs.add(key="gen_ai.request.model").value.string_value = "gpt-4o"
            in_tok = attrs.add(key="gen_ai.usage.input_tokens").value
            in_tok.double_value = float("nan")
            attrs.add(key="gen_ai.usage.output_tokens").value.int_value = 5
        elif sid == llmetry_id:
            attrs.add(key="traceloop.entity.name").value.string_value = "chat"
            attrs.add(key="gen_ai.operation.name").value.string_value = "chat"
            attrs.add(key="gen_ai.request.model").value.string_value = "gpt-4o"
            in_tok = attrs.add(key="gen_ai.usage.input_tokens").value
            in_tok.double_value = float("inf")
            attrs.add(key="gen_ai.usage.output_tokens").value.int_value = 7
        elif sid == langfuse_id:
            obs_type = attrs.add(key="langfuse.observation.type").value
            obs_type.string_value = "generation"
            model = attrs.add(key="langfuse.observation.model.name").value
            model.string_value = "gpt-4o"
            usage = attrs.add(key="langfuse.observation.usage_details").value
            usage.string_value = '{"input_tokens": NaN, "output_tokens": 9}'

    send_id_batch(
        (project, otel_id),
        (project, llmetry_id),
        (project, langfuse_id),
        (project, sibling_id),
        amend=amend,
    )

    stored = {s.pk: s for s in ObservationSpan.all_objects.filter(project=project)}
    assert set(stored) == {otel_id, llmetry_id, langfuse_id, sibling_id}
    assert stored[otel_id].prompt_tokens is None
    assert stored[otel_id].completion_tokens == 5
    assert stored[otel_id].cost == 0.0
    assert stored[llmetry_id].prompt_tokens is None
    assert stored[llmetry_id].completion_tokens == 7
    assert stored[llmetry_id].cost == 0.0
    assert stored[langfuse_id].prompt_tokens is None
    assert stored[langfuse_id].completion_tokens == 9
    assert stored[langfuse_id].cost == 0.0


def test_shared_paths_drop_unusable_token_counts_and_keep_batch(
    organization, workspace, send_id_batch
):
    """Non-finite, boolean, negative, and overflowing token counts on shared
    paths drop only those count fields while storing every span in the batch."""
    project = _project(organization, workspace, redaction=False)
    valid_id = "00f067aa0ba90361"
    traceloop_id = "00f067aa0ba90362"
    fi_nan_id = "00f067aa0ba90363"
    bool_id = "00f067aa0ba90364"
    neg_id = "00f067aa0ba90365"
    overflow_id = "00f067aa0ba90366"

    def amend(span):
        sid = span.span_id.hex()
        attrs = span.attributes
        if sid == valid_id:
            attrs.add(key="fi.span.kind").value.string_value = "LLM"
            attrs.add(key="llm.token_count.prompt").value.int_value = 11
            attrs.add(key="llm.token_count.completion").value.int_value = 4
        elif sid == traceloop_id:
            attrs.add(key="traceloop.entity.name").value.string_value = "chat"
            attrs.add(key="gen_ai.operation.name").value.string_value = "chat"
            attrs.add(key="gen_ai.request.model").value.string_value = "gpt-4o"
            prompt_attr = attrs.add(key="llm.usage.prompt_tokens").value
            prompt_attr.double_value = float("nan")
            attrs.add(key="gen_ai.usage.output_tokens").value.int_value = 5
        elif sid == fi_nan_id:
            attrs.add(key="fi.span.kind").value.string_value = "LLM"
            prompt_attr = attrs.add(key="llm.token_count.prompt").value
            prompt_attr.double_value = float("nan")
            attrs.add(key="llm.token_count.completion").value.int_value = 6
        elif sid == bool_id:
            attrs.add(key="fi.span.kind").value.string_value = "LLM"
            attrs.add(key="llm.token_count.prompt").value.bool_value = True
            attrs.add(key="llm.token_count.completion").value.int_value = 7
        elif sid == neg_id:
            attrs.add(key="fi.span.kind").value.string_value = "LLM"
            attrs.add(key="llm.token_count.prompt").value.int_value = -5
            attrs.add(key="llm.token_count.completion").value.int_value = 8
        elif sid == overflow_id:
            attrs.add(key="fi.span.kind").value.string_value = "LLM"
            attrs.add(key="llm.token_count.prompt").value.int_value = 2**31
            attrs.add(key="llm.token_count.completion").value.int_value = 9

    send_id_batch(
        (project, valid_id),
        (project, traceloop_id),
        (project, fi_nan_id),
        (project, bool_id),
        (project, neg_id),
        (project, overflow_id),
        amend=amend,
    )

    stored = {s.pk: s for s in ObservationSpan.all_objects.filter(project=project)}
    assert set(stored) == {
        valid_id,
        traceloop_id,
        fi_nan_id,
        bool_id,
        neg_id,
        overflow_id,
    }
    assert stored[valid_id].prompt_tokens == 11
    assert stored[valid_id].completion_tokens == 4
    expected_completions = {
        traceloop_id: 5,
        fi_nan_id: 6,
        bool_id: 7,
        neg_id: 8,
        overflow_id: 9,
    }
    for sid, comp in expected_completions.items():
        assert stored[sid].prompt_tokens is None, sid
        assert stored[sid].completion_tokens == comp, sid


def test_dropped_token_count_marks_cost_unknown_instead_of_partial_pricing(
    organization, workspace, user, send_id_batch
):
    """When either prompt or completion count is dropped, cost is treated as
    unknown rather than priced from the surviving side alone."""
    project = _project(organization, workspace, redaction=False)
    model_name = f"partial-cost-{uuid.uuid4().hex[:8]}"
    CustomAIModel.objects.create(
        organization=organization,
        workspace=workspace,
        user=user,
        user_model_id=model_name,
        provider="openai",
        input_token_cost=10.0,
        output_token_cost=20.0,
    )
    control_id = "00f067aa0ba90371"
    fi_id = "00f067aa0ba90372"
    otel_id = "00f067aa0ba90373"
    llmetry_id = "00f067aa0ba90374"
    langfuse_id = "00f067aa0ba90375"
    reported_id = "00f067aa0ba90376"

    def amend(span):
        sid = span.span_id.hex()
        attrs = span.attributes
        attrs.add(key="fi.normalization.profile").value.string_value = "synthetic"
        if sid == control_id:
            attrs.add(key="fi.span.kind").value.string_value = "LLM"
            attrs.add(key="llm.model_name").value.string_value = model_name
            attrs.add(key="llm.token_count.prompt").value.int_value = 1_000_000
            attrs.add(key="llm.token_count.completion").value.int_value = 1_000_000
        elif sid == fi_id:
            attrs.add(key="fi.span.kind").value.string_value = "LLM"
            attrs.add(key="llm.model_name").value.string_value = model_name
            prompt_attr = attrs.add(key="llm.token_count.prompt").value
            prompt_attr.double_value = float("nan")
            attrs.add(key="llm.token_count.completion").value.int_value = 1_000_000
        elif sid == otel_id:
            attrs.add(key="gen_ai.operation.name").value.string_value = "chat"
            attrs.add(key="gen_ai.request.model").value.string_value = model_name
            in_tok = attrs.add(key="gen_ai.usage.input_tokens").value
            in_tok.double_value = float("nan")
            attrs.add(key="gen_ai.usage.output_tokens").value.int_value = 1_000_000
        elif sid == llmetry_id:
            attrs.add(key="traceloop.entity.name").value.string_value = "chat"
            attrs.add(key="gen_ai.operation.name").value.string_value = "chat"
            attrs.add(key="gen_ai.request.model").value.string_value = model_name
            in_tok = attrs.add(key="gen_ai.usage.input_tokens").value
            in_tok.double_value = float("inf")
            attrs.add(key="gen_ai.usage.output_tokens").value.int_value = 1_000_000
        elif sid == langfuse_id:
            obs_type = attrs.add(key="langfuse.observation.type").value
            obs_type.string_value = "generation"
            model_attr = attrs.add(key="langfuse.observation.model.name").value
            model_attr.string_value = model_name
            usage = attrs.add(key="langfuse.observation.usage_details").value
            usage.string_value = '{"input_tokens": NaN, "output_tokens": 1000000}'
        elif sid == reported_id:
            attrs.add(key="fi.span.kind").value.string_value = "LLM"
            attrs.add(key="llm.model_name").value.string_value = model_name
            prompt_attr = attrs.add(key="llm.token_count.prompt").value
            prompt_attr.double_value = float("nan")
            attrs.add(key="llm.token_count.completion").value.int_value = 1_000_000
            attrs.add(key="gen_ai.cost.total").value.double_value = 0.75

    send_id_batch(
        (project, control_id),
        (project, fi_id),
        (project, otel_id),
        (project, llmetry_id),
        (project, langfuse_id),
        (project, reported_id),
        amend=amend,
    )

    stored = {s.pk: s for s in ObservationSpan.all_objects.filter(project=project)}
    assert stored[control_id].cost == pytest.approx(30.0)
    assert stored[control_id].span_attributes["fi.cost.kind"] == "estimated"
    for sid in (fi_id, otel_id, llmetry_id, langfuse_id):
        assert stored[sid].prompt_tokens is None, sid
        assert stored[sid].completion_tokens == 1_000_000, sid
        assert stored[sid].cost == 0.0, sid
        assert stored[sid].span_attributes["fi.cost.kind"] == "unknown", sid
        assert "_fi_dropped_token_count" not in stored[sid].span_attributes
    assert stored[reported_id].cost == pytest.approx(0.75)
    assert stored[reported_id].span_attributes["fi.cost.kind"] == "provider_reported"


@pytest.mark.parametrize("adapter_kind", ["otel_genai", "openllmetry", "langfuse"])
def test_non_numeric_usage_logs_no_part_of_value(
    organization, workspace, send_id_batch, adapter_kind
):
    """A non-numeric usage count never quotes the raw attribute value in either
    the raised exception or the batch logs, even before PII scrubbing runs."""
    project = _project(organization, workspace, redaction=True)
    sent = "00f067aa0ba90331"
    raw_secret = f"sensitive-usage-{EMAIL}"

    def amend(span):
        attrs = span.attributes
        if adapter_kind == "otel_genai":
            attrs.add(key="gen_ai.operation.name").value.string_value = "chat"
            attrs.add(key="gen_ai.request.model").value.string_value = "gpt-4o"
            in_tok = attrs.add(key="gen_ai.usage.input_tokens").value
            in_tok.string_value = raw_secret
        elif adapter_kind == "openllmetry":
            attrs.add(key="traceloop.entity.name").value.string_value = "chat"
            attrs.add(key="gen_ai.operation.name").value.string_value = "chat"
            attrs.add(key="gen_ai.request.model").value.string_value = "gpt-4o"
            in_tok = attrs.add(key="gen_ai.usage.input_tokens").value
            in_tok.string_value = raw_secret
        else:
            obs_type = attrs.add(key="langfuse.observation.type").value
            obs_type.string_value = "generation"
            model = attrs.add(key="langfuse.observation.model.name").value
            model.string_value = "gpt-4o"
            usage = attrs.add(key="langfuse.observation.usage_details").value
            usage.string_value = json.dumps({"input_tokens": raw_secret})

    with capture_logs() as logs, pytest.raises(NumberFieldError) as raised:
        send_id_batch((project, sent), amend=amend)

    assert str(raised.value) == "prompt_tokens must be a number"
    assert "sensitive-usage" not in str(raised.value)
    assert EMAIL not in str(raised.value)
    logged = json.dumps(logs, default=str)
    assert "sensitive-usage" not in logged
    assert EMAIL not in logged


@pytest.mark.parametrize("text", ["NaN", "1e309", '{"a": NaN}'])
def test_top_level_io_strings_with_nan_tokens_agree_across_copy_orm_and_trace(
    organization, workspace, send_id_batch, text
):
    """A top-level input or output string carrying NaN/overflow tokens keeps its
    literal text on COPY, matching the ORM fallback and Trace.bulk_update."""
    project = _project(organization, workspace, redaction=False)
    copy_id, orm_id = "00f067aa0ba90341", "00f067aa0ba90342"

    def amend(span):
        if span.span_id in {bytes.fromhex(copy_id), bytes.fromhex(orm_id)}:
            span.attributes.add(key="input.value").value.string_value = text
            span.attributes.add(key="output.value").value.string_value = text

    fallback = "observation_span_copy_pk_violation_falling_back"
    with capture_logs() as copy_logs:
        send_id_batch((project, copy_id), amend=amend)
    assert not any(entry["event"] == fallback for entry in copy_logs)

    with capture_logs() as orm_logs:
        send_id_batch((project, copy_id), (project, orm_id), amend=amend)
    assert any(entry["event"] == fallback for entry in orm_logs)

    copy_span = ObservationSpan.all_objects.get(project=project, pk=copy_id)
    orm_span = ObservationSpan.all_objects.get(project=project, pk=orm_id)
    copy_trace = Trace.all_objects.get(pk=uuid.uuid5(project.pk, copy_id))
    orm_trace = Trace.all_objects.get(pk=uuid.uuid5(project.pk, orm_id))
    for row in (copy_span, orm_span, copy_trace, orm_trace):
        assert row.input == text
        assert row.output == text


@pytest.mark.parametrize("repeat", [False, True], ids=["copy", "orm"])
def test_otel_genai_tool_nonfinite_io_stored_as_json_null(
    organization, workspace, send_id_batch, repeat
):
    """A whole non-finite OTel GenAI tool argument or result stores JSON null
    (not SQL NULL) on COPY, on the ORM fallback and on Trace.bulk_update."""
    project = _project(organization, workspace, redaction=False)
    earlier, sent = "00f067aa0ba90351", "00f067aa0ba90352"

    def amend(span):
        if span.span_id == bytes.fromhex(sent):
            attrs = span.attributes
            profile = attrs.add(key="fi.normalization.profile").value
            profile.string_value = "anthropic-csharp-native-12.56-13.3"
            attrs.add(key="gen_ai.operation.name").value.string_value = "execute_tool"
            attrs.add(key="gen_ai.tool.name").value.string_value = "lookup"
            args_val = attrs.add(key="gen_ai.tool.call.arguments").value
            args_val.double_value = float("nan")
            result_val = attrs.add(key="gen_ai.tool.call.result").value
            result_val.double_value = float("-inf")

    if repeat:
        send_id_batch((project, earlier))
    with capture_logs() as logs:
        send_id_batch((project, earlier), (project, sent), amend=amend)

    fallback = "observation_span_copy_pk_violation_falling_back"
    assert any(entry["event"] == fallback for entry in logs) is repeat
    stored = (
        ObservationSpan.all_objects.filter(project=project, pk=sent),
        Trace.all_objects.filter(pk=uuid.uuid5(project.pk, sent)),
    )
    for rows in stored:
        for column in ("input", "output"):
            assert rows.filter(**{f"{column}__isnull": False}).exists(), column
            assert getattr(rows.get(), column) is None, column


def test_json_batch_drops_nan_trace_id_and_non_string_keys_keeping_siblings(
    organization, workspace, user, monkeypatch
):
    """A JSON batch drops spans whose trace_id is NaN one at a time with a
    counted warning and ignores non-string attribute keys while storing valid
    sibling spans."""
    project = _project(organization, workspace, redaction=False)
    before_id = "00f067aa0ba90381"
    dropped_id = "00f067aa0ba90382"
    after_id = "00f067aa0ba90383"
    t_before = uuid.uuid5(project.pk, before_id).hex
    t_after = uuid.uuid5(project.pk, after_id).hex
    payload = (
        '{"resource_spans": [{"resource": {"attributes": ['
        f'{{"key": "project_name", "value": {{"string_value": "{project.name}"}}}}, '
        '{"key": "project_type", "value": {"string_value": "observe"}}'
        ']}, "scope_spans": [{"spans": ['
        f'{{"trace_id": "{t_before}", "span_id": "{before_id}", "name": "before", '
        '"start_time_unix_nano": 1700000000000000000, '
        '"end_time_unix_nano": 1700000001000000000, '
        '"attributes": [{"key": "note", "value": {"string_value": "ok"}}]}, '
        f'{{"trace_id": NaN, "span_id": "{dropped_id}", "name": "missing-trace", '
        '"start_time_unix_nano": 1700000000000000000, '
        '"end_time_unix_nano": 1700000001000000000, '
        '"attributes": [{"key": "note", "value": {"string_value": "drop"}}]}, '
        f'{{"trace_id": "{t_after}", "span_id": "{after_id}", "name": "after", '
        '"start_time_unix_nano": 1700000000000000000, '
        '"end_time_unix_nano": 1700000001000000000, '
        '"attributes": ['
        '{"key": NaN, "value": {"string_value": "ignore"}}, '
        '{"key": "langfuse.observation.type", "value": {"string_value": "span"}}, '
        '{"key": "langfuse.trace.id", "value": {"string_value": "lf-1"}}'
        "]}"
        "]}]}]}"
    ).encode()

    monkeypatch.setattr(trace_ingestion.payload_storage, "retrieve", lambda _: payload)
    monkeypatch.setattr(trace_ingestion, "emit_span_ingestion_usage", mock.Mock())
    with capture_logs() as logs:
        trace_ingestion.bulk_create_observation_span_task._original_func(
            "json-nan-trace-id",
            str(organization.pk),
            str(user.pk),
            str(workspace.pk),
            "json",
        )

    stored = ObservationSpan.all_objects.filter(project=project)
    assert set(stored.values_list("pk", flat=True)) == {before_id, after_id}
    after = stored.get(pk=after_id)
    assert after.span_attributes["fi.external.langfuse.skills"] == {
        "langfuse.trace.id": "lf-1"
    }
    warnings = [
        entry
        for entry in logs
        if entry["event"] == "trace_ingestion_missing_id_spans_skipped"
    ]
    assert len(warnings) == 1
    assert warnings[0]["skipped_spans"] == 1
