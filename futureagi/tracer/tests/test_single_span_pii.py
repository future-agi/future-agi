"""PII redaction on the single-span OTel ingest path (create_otel_span)."""

import concurrent.futures
import json
import re
import uuid
from types import SimpleNamespace
from unittest import mock

import pytest
from django.db import OperationalError
from django.test import override_settings
from rest_framework import status
from structlog.testing import capture_logs

from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.custom_models import CustomAIModel
from tfc.middleware.workspace_context import set_workspace_context
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.curated_writer import CuratedEndUser
from tracer.services.clickhouse.v2.deterministic_id import deterministic_end_user_id
from tracer.tests.id_tokens import (
    TEST_ID_TOKEN_SECRET,
    assert_collision_logged,
    expected_id_token,
)
from tracer.utils import create_otel_span as otel_span_module
from tracer.utils import otel, pii_scrubber
from tracer.utils.create_otel_span import (
    SpanFieldValueError,
    create_single_otel_span,
    scrub_pii_in_otel_spans,
    scrub_pii_in_span_rows,
)
from tracer.utils.otel import (
    NumberFieldError,
    _convert_single_span,
    convert_otel_span_to_observation_span,
)
from tracer.utils.skill_attributes import (
    LANGFUSE_SKILLS,
    MARKER_PREFIX,
    NATIVE_AVAILABILITY,
)

SINGLE_SPAN_INGEST = "/tracer/observation-span/create_otel_span/"
BULK_INGEST = "/tracer/observation-span/bulk_create/"
# Where the endpoint looks up the span conversion and store it calls.
VIEW = "tracer.views.observation_span"
EMAIL = "jane.doe@example.com"
EMAIL_2 = "john.roe@example.com"
TOKEN = "<EMAIL_ADDRESS>"
# The endpoint's fixed answer to a payload conversion refuses.
PAYLOAD_UNREADABLE = "The span payload could not be read."
# Conversion's fixed message for events that are not a list.
EVENTS_NOT_A_LIST = "events must be a list"
# Token count attributes, each with the field conversion reads it into.
TOKEN_COUNT_KEYS = [
    ("llm.token_count.prompt", "prompt_tokens"),
    ("llm.token_count.completion", "completion_tokens"),
    ("llm.token_count.total", "total_tokens"),
]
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


@pytest.fixture
def engines():
    analyzer = mock.Mock()
    analyzer.analyze = mock.Mock(side_effect=_find)
    with (
        override_settings(ID_TOKEN_SECRET=TEST_ID_TOKEN_SECRET),
        mock.patch.object(pii_scrubber, "_ensure_engines", return_value=True),
        mock.patch.object(pii_scrubber, "_analyzer", analyzer),
        mock.patch.object(
            pii_scrubber, "scrub_pii_in_string", side_effect=_scrub
        ) as scrub,
    ):
        yield scrub


def _project(organization, workspace, *, redaction, name=None):
    return Project.objects.create(
        name=name or f"pii-single-span-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={"pii_redaction_enabled": redaction},
    )


def _other_workspace(organization, user):
    return Workspace.objects.create(
        name=f"Second Workspace {uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


def _span(project):
    return {
        "trace_id": uuid.uuid4().hex,
        "span_id": uuid.uuid4().hex,
        "parent_id": None,
        "name": "root",
        "start_time": 1_700_000_000_000_000_000,
        "end_time": 1_700_000_001_000_000_000,
        "attributes": {"fi.span.kind": "CHAIN", "input.value": f"Contact {EMAIL}"},
        "resource": {
            "attributes": {"user.query": f"Reach {EMAIL}", "service.name": "svc"},
        },
        "events": [],
        "status": "OK",
        "project_name": project.name,
        "project_type": "observe",
    }


def _event(message):
    return {
        "name": "exception",
        "timestamp": 1_700_000_000_500_000_000,
        "attributes": {"exception.type": "ValueError", "exception.message": message},
    }


def _event_with_other_keys(value):
    """An event whose name, attributes and extra key each carry *value*."""
    return {
        "name": f"exception for {value}",
        "timestamp": 1_700_000_000_500_000_000,
        "message": f"Failed for {value}",
        "attributes": {"exception.message": f"Failed for {value}"},
    }


def _with_tokens(sent):
    """*sent* with each planted email replaced by its token."""
    return json.loads(json.dumps(sent).replace(EMAIL, TOKEN))


# Events that are not a list.
_EVENTS_NOT_A_LIST = [
    f"Failed for {EMAIL}",
    {"attributes": {"exception.message": f"Failed for {EMAIL}"}},
]
# Event entries whose attributes are not an object.
_EVENTS_WITH_UNREADABLE_ATTRIBUTES = [
    [{"name": "exception", "attributes": [f"Failed for {EMAIL}"]}],
    [{"name": "exception", "attributes": f"Failed for {EMAIL}"}],
]
_UNREADABLE_EVENTS = _EVENTS_NOT_A_LIST + _EVENTS_WITH_UNREADABLE_ATTRIBUTES
# Events that are not a list, refused for every project: text, a JSON text of a
# list, and an object.
_EVENTS_OF_ANOTHER_TYPE = [
    f"Failed for {EMAIL}",
    json.dumps([_event(f"Failed for {EMAIL}")]),
    {"attributes": {"exception.message": f"Failed for {EMAIL}"}},
]


def _convert_stub(data, *_args, **_kwargs):
    """Stand in for conversion without changing the sent ids."""
    row = {"id": data["span_id"], "parent_span_id": data.get("parent_id")}
    return {"observation_span": row, "id_pairs": [(row["id"], row["id"])]}


def _store_stub(parsed, *_args):
    """Stands in for the endpoint's store: a stored span with the sent id."""
    return mock.Mock(id=parsed["observation_span"]["id"])


def _ingest(project, organization, user, workspace):
    span = create_single_otel_span(
        _span(project), str(organization.id), str(user.id), str(workspace.id)
    )
    span.refresh_from_db()
    trace = Trace.objects.get(id=span.trace_id)
    stored = [span.span_attributes, span.input, span.resource_attributes, trace.input]
    return span, json.dumps(stored, default=str)


@pytest.mark.django_db
def test_enabled_project_stores_span_and_resource_emails_as_tokens(
    organization, user, workspace, engines
):
    project = _project(organization, workspace, redaction=True)

    span, stored = _ingest(project, organization, user, workspace)

    assert EMAIL not in stored
    assert TOKEN in json.dumps(span.span_attributes)
    assert span.resource_attributes == {
        "user.query": f"Reach {TOKEN}",
        "service.name": "svc",
    }


@pytest.mark.django_db
def test_disabled_project_is_stored_unchanged(organization, user, workspace, engines):
    project = _project(organization, workspace, redaction=False)

    span, stored = _ingest(project, organization, user, workspace)

    engines.assert_not_called()
    assert TOKEN not in stored
    assert f"Contact {EMAIL}" in json.dumps(span.span_attributes)
    assert span.resource_attributes == {
        "user.query": f"Reach {EMAIL}",
        "service.name": "svc",
    }


@pytest.mark.django_db
@pytest.mark.parametrize("redacting", ["given", "default"])
def test_only_the_project_in_the_given_workspace_decides(
    organization, user, workspace, engines, redacting
):
    """Two projects share a name and type in different workspaces. The span is
    stored in the one in the workspace it is sent with, so only that one decides."""
    other = _other_workspace(organization, user)
    project = _project(organization, other, redaction=redacting == "given")
    _project(
        organization, workspace, redaction=redacting == "default", name=project.name
    )

    # A request in that workspace runs with it as the context.
    set_workspace_context(workspace=other, organization=organization, user=user)
    span, stored = _ingest(project, organization, user, other)

    assert span.project_id == project.id
    assert (EMAIL in stored) is (redacting == "default")


@pytest.mark.django_db
def test_a_batch_without_a_workspace_uses_the_default_workspace_project(
    organization, user, workspace, engines
):
    """A redacting project of the same name in another workspace is not merged in."""
    other = _other_workspace(organization, user)
    project = _project(organization, other, redaction=True)
    _project(organization, workspace, redaction=False, name=project.name)
    probe = _span(project)

    scrub_pii_in_otel_spans([probe], str(organization.id))

    engines.assert_not_called()
    assert f"Contact {EMAIL}" in json.dumps(probe)


@pytest.mark.django_db
@pytest.mark.parametrize("project_type", ["observe", "experiment", None, "unknown"])
def test_the_span_project_type_does_not_decide(
    organization, workspace, engines, project_type
):
    """The setting is name-wide: the redacting observe project of the name
    redacts a span of any project type, including one stored in an experiment
    project of that name."""
    project = _project(organization, workspace, redaction=True)
    probe = _span(project)
    probe["project_type"] = project_type

    scrub_pii_in_otel_spans([probe], str(organization.id), workspace.id)

    assert EMAIL not in json.dumps(probe)


@pytest.mark.django_db
def test_a_project_type_that_is_not_text_is_left_for_conversion(
    organization, workspace, engines
):
    """Conversion stores such a span in an experiment project, as it does for an
    unknown type, so the scrub must not fail on it."""
    project = _project(organization, workspace, redaction=False)
    probe = _span(project)
    probe["project_type"] = []
    sent = json.dumps(probe)

    scrub_pii_in_otel_spans([probe], str(organization.id), workspace.id)

    engines.assert_not_called()
    assert json.dumps(probe) == sent


@pytest.mark.django_db
def test_adapter_attributes_are_scrubbed_only_for_the_redacting_project(
    organization, workspace, engines
):
    key = "langfuse.observation.input"
    enabled = _span(_project(organization, workspace, redaction=True))
    disabled = _span(_project(organization, workspace, redaction=False))
    for span in (enabled, disabled):
        span["attributes"] = {"fi.span.kind": "CHAIN", key: f"Contact {EMAIL}"}

    scrub_pii_in_otel_spans([disabled, enabled], str(organization.id), workspace.id)

    assert disabled["attributes"][key] == f"Contact {EMAIL}"
    assert enabled["attributes"][key] == f"Contact {TOKEN}"


@pytest.mark.django_db
def test_resource_attributes_that_are_not_an_object_pass_without_redaction(
    organization, workspace, engines
):
    project = _project(organization, workspace, redaction=False)
    probe = _span(project)
    probe["resource"]["attributes"] = [f"Reach {EMAIL}"]

    scrub_pii_in_otel_spans([probe], str(organization.id), workspace.id)

    engines.assert_not_called()
    assert probe["resource"]["attributes"] == [f"Reach {EMAIL}"]


@pytest.mark.django_db
def test_event_attributes_are_scrubbed_only_for_the_redacting_project(
    organization, workspace, engines
):
    enabled = _span(_project(organization, workspace, redaction=True))
    disabled = _span(_project(organization, workspace, redaction=False))
    for span in (enabled, disabled):
        span["events"] = [_event(f"Failed for {EMAIL}")]
    sent = enabled["events"]

    scrub_pii_in_otel_spans([disabled, enabled], str(organization.id), workspace.id)

    assert disabled["events"] == [_event(f"Failed for {EMAIL}")]
    assert enabled["events"] == [_event(f"Failed for {TOKEN}")]
    # The scrubbed events replace the list that was sent, which is not edited.
    assert sent == [_event(f"Failed for {EMAIL}")]


@pytest.mark.django_db
@pytest.mark.parametrize("events", _EVENTS_NOT_A_LIST)
def test_events_that_are_not_a_list_are_left_as_sent(
    organization, workspace, engines, events
):
    """Events that are not a list are left for conversion, which does not store
    them (see test_events_the_scrubber_cannot_read_are_rejected)."""
    project = _project(organization, workspace, redaction=True)
    probe = _span(project)
    probe["events"] = events
    sent = json.dumps(events)

    scrub_pii_in_otel_spans([probe], str(organization.id), workspace.id)

    assert json.dumps(probe["events"]) == sent


@pytest.mark.django_db
@pytest.mark.parametrize("events", _EVENTS_WITH_UNREADABLE_ATTRIBUTES)
def test_event_entries_with_unreadable_attributes_are_scrubbed_whole(
    organization, workspace, engines, events
):
    """As on bulk create, an entry that is not a well-formed event is scrubbed
    whole; conversion then refuses it (see
    test_events_the_scrubber_cannot_read_are_rejected)."""
    project = _project(organization, workspace, redaction=True)
    probe = _span(project)
    probe["events"] = events

    scrub_pii_in_otel_spans([probe], str(organization.id), workspace.id)

    assert probe["events"] == _with_tokens(events)


@pytest.mark.django_db
def test_every_value_of_an_event_is_scrubbed_only_for_the_redacting_project(
    organization, workspace, engines
):
    """The event's name and a key beside its attributes are scrubbed too, as on
    bulk create; keys and the timestamp are kept."""
    enabled = _span(_project(organization, workspace, redaction=True))
    disabled = _span(_project(organization, workspace, redaction=False))
    for span in (enabled, disabled):
        span["events"] = [_event_with_other_keys(EMAIL)]

    scrub_pii_in_otel_spans([disabled, enabled], str(organization.id), workspace.id)

    assert disabled["events"] == [_event_with_other_keys(EMAIL)]
    assert enabled["events"] == [_event_with_other_keys(TOKEN)]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "attributes",
    [
        {"Langfuse.Observation.Input": f"Contact {EMAIL}"},
        {"langfuse": {"observation": {"input": f"Contact {EMAIL}"}}},
        {"langfuse.observation": {"input": f"Contact {EMAIL}"}},
        {"traceloop": {"association": {"properties": {"to": f"Contact {EMAIL}"}}}},
        # Lists on the way to an adapter key are walked too.
        {"langfuse": [{"observation": {"input": f"Contact {EMAIL}"}}]},
        {"langfuse.observation": [[{"input": f"Contact {EMAIL}"}]]},
        {"traceloop": {"association": [{"properties": {"to": f"Contact {EMAIL}"}}]}},
    ],
)
def test_adapter_keys_match_in_any_case_and_through_nested_objects(
    organization, workspace, engines, attributes
):
    project = _project(organization, workspace, redaction=True)
    probe = _span(project)
    probe["attributes"] = {"fi.span.kind": "CHAIN", **attributes}

    scrub_pii_in_otel_spans([probe], str(organization.id), workspace.id)

    assert probe["attributes"] == {"fi.span.kind": "CHAIN", **_with_tokens(attributes)}


@pytest.mark.django_db
def test_a_value_nested_past_the_adapter_walk_bound_is_scrubbed_whole(
    organization, workspace, engines
):
    """Within the bound, text directly under ``langfuse`` is no adapter key and is
    kept; nested past it, the walk stops and scrubs the value whole."""
    project = _project(organization, workspace, redaction=True)
    shallow = _span(project)
    deep = _span(project)
    shallow["attributes"] = {"langfuse": [[f"Contact {EMAIL}"]]}
    nested = f"Contact {EMAIL}"
    for _level in range(12):
        nested = [nested]
    deep["attributes"] = {"langfuse": nested}

    scrub_pii_in_otel_spans([shallow, deep], str(organization.id), workspace.id)

    assert shallow["attributes"] == {"langfuse": [[f"Contact {EMAIL}"]]}
    assert deep["attributes"] == {"langfuse": _with_tokens(nested)}


@pytest.mark.django_db
@pytest.mark.parametrize("redacting", ["request", "default"])
def test_the_request_workspace_decides_and_reaches_conversion(
    auth_client, organization, user, workspace, engines, redacting
):
    """On the endpoint, the request's workspace picks the project for the scrub,
    and conversion is given the same workspace."""
    other = _other_workspace(organization, user)
    project = _project(organization, other, redaction=redacting == "request")
    _project(
        organization, workspace, redaction=redacting == "default", name=project.name
    )
    payload = [_span(project)]
    auth_client.set_workspace(other)

    with mock.patch.object(concurrent.futures, "ThreadPoolExecutor", _InlinePool):
        response = auth_client.post(SINGLE_SPAN_INGEST, payload, format="json")

    assert response.status_code == status.HTTP_201_CREATED
    stored = ObservationSpan.no_workspace_objects.get(pk=payload[0]["span_id"])
    assert stored.project_id == project.pk
    value = TOKEN if redacting == "request" else EMAIL
    assert stored.input == f"Contact {value}"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "key",
    [
        "traceloop.entity.input",
        "traceloop.entity.output",
        "traceloop.association.properties.contact",
        "langfuse.observation.input",
        "langfuse.observation.output",
        "langfuse.observation.metadata",
        "langfuse.observation.metadata.contact",
        "langfuse.trace.input",
        "langfuse.trace.output",
        "langfuse.trace.metadata",
        "fi.llm.input",
        "fi.llm.output",
        "raw.input",
        "raw.output",
    ],
)
def test_adapter_source_attributes_are_stored_as_tokens(
    organization, user, workspace, engines, key
):
    """Batch ingestion's adapters move most of these values to other keys or drop
    them, and the batch scrubber's key match misses the input and output keys
    conversion reads. This path stores them under the key they were sent with."""
    project = _project(organization, workspace, redaction=True)
    data = _span(project)
    data["attributes"] = {"fi.span.kind": "CHAIN", key: f"Contact {EMAIL}"}

    span = create_single_otel_span(
        data, str(organization.id), str(user.id), str(workspace.id)
    )
    span.refresh_from_db()

    stored = json.dumps(
        [span.span_attributes, span.eval_attributes, span.input, span.output],
        default=str,
    )
    assert EMAIL not in stored
    assert f"Contact {TOKEN}" in stored


@pytest.mark.django_db
@pytest.mark.parametrize(
    "key,column",
    [
        ("fi.llm.input", "input"),
        ("raw.input", "input"),
        ("fi.llm.output", "output"),
        ("raw.output", "output"),
    ],
)
def test_input_and_output_keys_reach_their_columns_as_tokens(
    organization, user, workspace, engines, key, column
):
    """Conversion reads these keys into the span's and the trace's input and
    output."""
    project = _project(organization, workspace, redaction=True)
    data = _span(project)
    data["attributes"] = {"fi.span.kind": "CHAIN", key: f"Contact {EMAIL}"}

    span = create_single_otel_span(
        data, str(organization.id), str(user.id), str(workspace.id)
    )
    span.refresh_from_db()
    trace = Trace.objects.get(id=span.trace_id)

    for stored in (getattr(span, column), getattr(trace, column)):
        text = json.dumps(stored, default=str)
        assert EMAIL not in text
        assert f"Contact {TOKEN}" in text


_AVAILABILITY = [{"name": "refund-policy", "contact": EMAIL}]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "attributes",
    [
        pytest.param({NATIVE_AVAILABILITY: json.dumps(_AVAILABILITY)}, id="text"),
        pytest.param({NATIVE_AVAILABILITY: _AVAILABILITY}, id="list"),
    ],
)
def test_native_skill_availability_is_stored_as_tokens(
    organization, user, workspace, engines, attributes
):
    """This path stores native availability as sent; the scrub it shares with
    batch ingestion covers every shape."""
    project = _project(organization, workspace, redaction=True)
    data = _span(project)
    data["attributes"] = {"fi.span.kind": "CHAIN", **attributes}

    span = create_single_otel_span(
        data, str(organization.id), str(user.id), str(workspace.id)
    )
    span.refresh_from_db()

    stored = json.dumps([span.span_attributes, span.eval_attributes], default=str)
    assert EMAIL not in stored
    assert TOKEN in stored


@pytest.mark.django_db
@pytest.mark.parametrize(
    "availability",
    [json.dumps(_AVAILABILITY), _AVAILABILITY],
    ids=["text", "list"],
)
def test_rest_single_span_stores_decoded_skill_availability_without_redaction(
    auth_client, organization, user, workspace, availability
):
    """JSON text and list payloads are both stored as the decoded list, with the
    contact kept when the project's PII redaction is off."""
    project = _project(organization, workspace, redaction=False)
    data = _span(project)
    data["attributes"] = {
        "fi.span.kind": "CHAIN",
        NATIVE_AVAILABILITY: availability,
    }

    with mock.patch.object(concurrent.futures, "ThreadPoolExecutor", _InlinePool):
        response = auth_client.post(SINGLE_SPAN_INGEST, [data], format="json")

    assert response.status_code == status.HTTP_201_CREATED, response.content
    stored = ObservationSpan.no_workspace_objects.get(pk=data["span_id"])
    for attributes in (stored.span_attributes, stored.eval_attributes):
        assert attributes[NATIVE_AVAILABILITY] == _AVAILABILITY


@pytest.mark.django_db
def test_skill_read_markers_sent_with_the_span_are_not_stored(
    auth_client, organization, user, workspace
):
    """Only batch ingestion's adapters set a skill-read marker. This path runs
    none, so a marker in the payload is dropped before the span is stored."""
    project = _project(organization, workspace, redaction=False)
    data = _span(project)
    data["attributes"] = {
        "fi.span.kind": "CHAIN",
        MARKER_PREFIX + "evidence": "agent_read_unverified",
        "fi.external.skill_\x00read.name": "nul-marker",
        MARKER_PREFIX + "name": "refund-policy",
        MARKER_PREFIX + "tool": "Read",
    }

    with mock.patch.object(concurrent.futures, "ThreadPoolExecutor", _InlinePool):
        response = auth_client.post(SINGLE_SPAN_INGEST, [data], format="json")

    assert response.status_code == status.HTTP_201_CREATED, response.content
    span = ObservationSpan.no_workspace_objects.get(pk=data["span_id"])
    for stored in (span.span_attributes, span.eval_attributes):
        assert stored["fi.span.kind"] == "CHAIN"
        assert not [
            key for key in stored if key.replace("\x00", "").startswith(MARKER_PREFIX)
        ]


@pytest.mark.django_db
def test_retained_skill_metadata_keys_sent_with_the_span_are_not_stored(
    organization, user, workspace
):
    """Only the server's normalizer writes the retained skill metadata."""
    project = _project(organization, workspace, redaction=False)
    data = _span(project)
    data["attributes"] = {
        "fi.span.kind": "CHAIN",
        LANGFUSE_SKILLS: {"loaded_skills": [{"name": "refund-policy"}]},
        "fi.external.langfuse.skills_status": "retained",
    }

    span = create_single_otel_span(
        data, str(organization.id), str(user.id), str(workspace.id)
    )
    span.refresh_from_db()

    for stored in (span.span_attributes, span.eval_attributes):
        assert stored["fi.span.kind"] == "CHAIN"
        assert LANGFUSE_SKILLS not in stored
        assert "fi.external.langfuse.skills_status" not in stored


@pytest.mark.django_db
def test_event_attributes_are_stored_as_tokens(organization, user, workspace, engines):
    """Conversion stores the span's events as they reach it."""
    project = _project(organization, workspace, redaction=True)
    data = _span(project)
    data["events"] = [_event(f"Failed for {EMAIL}")]

    span = create_single_otel_span(
        data, str(organization.id), str(user.id), str(workspace.id)
    )
    span.refresh_from_db()

    assert EMAIL not in json.dumps(span.span_events, default=str)
    assert span.span_events == [_event(f"Failed for {TOKEN}")]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "event",
    [
        _event_with_other_keys(EMAIL),
        {"name": f"exception for {EMAIL}", "message": f"Failed for {EMAIL}"},
        {"name": "exception", "attributes": {}, "message": f"Failed for {EMAIL}"},
        {"name": "exception", "attributes": "", "message": f"Failed for {EMAIL}"},
        {"name": "exception", "attributes": [], "message": f"Failed for {EMAIL}"},
    ],
)
def test_event_names_and_other_event_keys_are_stored_as_tokens(
    organization, user, workspace, engines, event
):
    """Without a producer profile, conversion stores the events as they reach
    it, including an event's name and any key beside its attributes."""
    project = _project(organization, workspace, redaction=True)
    data = _span(project)
    data["events"] = [event]

    span = create_single_otel_span(
        data, str(organization.id), str(user.id), str(workspace.id)
    )
    span.refresh_from_db()

    assert EMAIL not in json.dumps(span.span_events, default=str)
    assert span.span_events == [_with_tokens(event)]


@pytest.mark.django_db
def test_event_names_and_other_event_keys_are_stored_as_sent_without_redaction(
    organization, user, workspace, engines
):
    project = _project(organization, workspace, redaction=False)
    data = _span(project)
    data["events"] = [_event_with_other_keys(EMAIL)]

    span = create_single_otel_span(
        data, str(organization.id), str(user.id), str(workspace.id)
    )
    span.refresh_from_db()

    engines.assert_not_called()
    assert span.span_events == [_event_with_other_keys(EMAIL)]


@pytest.mark.django_db
def test_the_endpoint_hands_conversion_events_with_every_value_scrubbed(
    auth_client, organization, workspace, engines
):
    project = _project(organization, workspace, redaction=True)
    payload = [_span(project)]
    payload[0]["events"] = [_event_with_other_keys(EMAIL)]

    with (
        mock.patch(f"{VIEW}.prepare_otel_span", side_effect=_convert_stub) as convert,
        mock.patch(f"{VIEW}.store_otel_span", side_effect=_store_stub),
    ):
        response = auth_client.post(SINGLE_SPAN_INGEST, payload, format="json")

    assert response.status_code == status.HTTP_201_CREATED
    (data, *_rest), _kwargs = convert.call_args
    assert data["events"] == [_event_with_other_keys(TOKEN)]


def _latency_error(organization, user, workspace):
    """The error conversion raises for a latency that is not a number."""
    project = _project(organization, workspace, redaction=False)
    data = _span(project)
    data["latency"] = f"slow for {EMAIL}"
    with pytest.raises(ValueError) as raised:
        create_single_otel_span(
            data, str(organization.id), str(user.id), str(workspace.id)
        )
    assert not ObservationSpan.objects.filter(id=data["span_id"]).exists()
    return raised.value


@pytest.mark.django_db
def test_a_latency_that_is_not_a_number_is_refused_without_its_value(
    organization, user, workspace
):
    error = _latency_error(organization, user, workspace)

    assert str(error) == "latency must be a number"
    # Not chained to the conversion error, whose text quotes the value.
    assert error.__cause__ is None
    assert error.__suppress_context__


@pytest.mark.django_db
def test_the_endpoint_answers_a_latency_that_is_not_a_number_without_its_value(
    auth_client, organization, user, workspace
):
    error = _latency_error(organization, user, workspace)
    payload = [_span(_project(organization, workspace, redaction=False))]

    with (
        mock.patch(f"{VIEW}.prepare_otel_span", side_effect=error),
        capture_logs() as logs,
    ):
        response = auth_client.post(SINGLE_SPAN_INGEST, payload, format="json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    body = json.dumps(response.json())
    assert "latency must be a number" in body
    assert EMAIL not in body
    rejected = [e for e in logs if e["event"] == "otel_span_number_field_rejected"]
    assert len(rejected) == 1
    assert rejected[0]["field"] == "latency"
    assert not any(entry.get("exc_info") for entry in logs)
    assert EMAIL not in json.dumps(logs, default=str)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "error,event",
    [
        (RuntimeError(f"failed for {EMAIL}"), "otel_span_create_failed"),
        (ValueError(f"cannot read {EMAIL}"), "otel_span_payload_rejected"),
    ],
)
def test_the_endpoint_logs_an_error_by_its_class_only(
    auth_client, organization, workspace, error, event
):
    """An error's text and traceback can quote the request; neither is logged."""
    project = _project(organization, workspace, redaction=False)

    with (
        mock.patch(f"{VIEW}.prepare_otel_span", side_effect=error),
        capture_logs() as logs,
    ):
        auth_client.post(SINGLE_SPAN_INGEST, [_span(project)], format="json")

    logged = [e for e in logs if e["event"] == event]
    assert len(logged) == 1
    assert logged[0]["error_type"] == type(error).__name__
    assert not any(entry.get("exc_info") for entry in logs)
    assert EMAIL not in json.dumps(logs, default=str)


@pytest.mark.django_db
def test_resource_attributes_the_scrubber_cannot_read_are_rejected(
    organization, user, workspace, engines
):
    project = _project(organization, workspace, redaction=True)
    data = _span(project)
    data["resource"]["attributes"] = [f"Reach {EMAIL}"]

    with pytest.raises(ValueError, match="resource.attributes"):
        create_single_otel_span(
            data, str(organization.id), str(user.id), str(workspace.id)
        )

    assert not ObservationSpan.objects.filter(id=data["span_id"]).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("events", _UNREADABLE_EVENTS)
def test_events_the_scrubber_cannot_read_are_rejected(
    organization, user, workspace, engines, events
):
    """Conversion cannot read these shapes, so a redacting project's span is not
    stored with them. The scrub leaves events that are not a list as sent, so if
    conversion ever accepts them, it must scrub them first."""
    project = _project(organization, workspace, redaction=True)
    data = _span(project)
    data["events"] = events

    # Any ValueError: a deliberate check before conversion would also do.
    with pytest.raises(ValueError):
        create_single_otel_span(
            data, str(organization.id), str(user.id), str(workspace.id)
        )

    assert not ObservationSpan.objects.filter(id=data["span_id"]).exists()


@pytest.mark.django_db
def test_a_scrub_failure_stores_no_span_of_the_request(
    auth_client, organization, workspace
):
    """The span that needs no redaction comes first, so storing span by span
    would store it before the failing one."""
    enabled = _project(organization, workspace, redaction=True)
    disabled = _project(organization, workspace, redaction=False)
    payload = [_span(disabled), _span(enabled)]

    with (
        mock.patch.object(pii_scrubber, "_ensure_engines", return_value=False) as init,
        mock.patch("tracer.views.observation_span.logger") as log,
        mock.patch(f"{VIEW}.prepare_otel_span") as convert,
    ):
        response = auth_client.post(SINGLE_SPAN_INGEST, payload, format="json")

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    init.assert_called()
    convert.assert_not_called()
    assert log.warning.call_args.args == ("pii_scrub_span_rejected",)
    log.exception.assert_not_called()
    assert EMAIL not in json.dumps(response.json())


# --- Typed fields, events of another type and the top-level text fields -------


def _with_token_count(project, key):
    """A span that reports its own cost, so no cost is estimated from its token
    counts, with a token count under *key* that is not a number."""
    data = _span(project)
    data["attributes"].update({"gen_ai.cost.total": 0.5, key: f"count {EMAIL}"})
    return data


@pytest.mark.django_db
@pytest.mark.parametrize("key,field", TOKEN_COUNT_KEYS)
def test_a_token_count_that_is_not_a_number_is_refused_without_its_value(
    organization, user, workspace, key, field
):
    """Refused where it is read, before the row's own error could quote it."""
    data = _with_token_count(_project(organization, workspace, redaction=False), key)

    with pytest.raises(NumberFieldError) as raised:
        create_single_otel_span(
            data, str(organization.id), str(user.id), str(workspace.id)
        )

    assert str(raised.value) == f"{field} must be a number"
    assert raised.value.__cause__ is None
    assert not ObservationSpan.objects.filter(id=data["span_id"]).exists()


@pytest.mark.django_db
def test_single_span_drops_nonfinite_token_count_and_keeps_span(
    auth_client, organization, user, workspace
):
    """A REST single span with a non-finite token count drops only that count,
    keeps the span, and treats cost as unknown instead of pricing partially."""
    project = _project(organization, workspace, redaction=False)
    direct = _span(project)
    direct["attributes"].update(
        {
            "fi.span.kind": "LLM",
            "llm.model_name": "gpt-4o",
            "llm.token_count.prompt": float("nan"),
            "llm.token_count.completion": 5,
        }
    )

    stored = create_single_otel_span(
        direct, str(organization.id), str(user.id), str(workspace.id)
    )
    stored.refresh_from_db()
    assert stored.prompt_tokens is None
    assert stored.completion_tokens == 5
    assert stored.cost == 0.0
    assert stored.span_attributes["llm.token_count.prompt"] is None

    http_span = _span(project)
    http_span["attributes"].update(
        {
            "fi.span.kind": "LLM",
            "llm.model_name": "gpt-4o",
            "llm.token_count.prompt": "__INF_TOKEN__",
            "llm.token_count.completion": 5,
        }
    )
    raw_body = json.dumps([http_span]).replace('"__INF_TOKEN__"', "1e400").encode()
    with mock.patch.object(concurrent.futures, "ThreadPoolExecutor", _InlinePool):
        response = auth_client.post(
            SINGLE_SPAN_INGEST, data=raw_body, content_type="application/json"
        )

    assert response.status_code == status.HTTP_201_CREATED, response.content
    http_stored = ObservationSpan.all_objects.get(
        project=project, pk=http_span["span_id"]
    )
    assert http_stored.prompt_tokens is None
    assert http_stored.completion_tokens == 5
    assert http_stored.cost == 0.0
    assert http_stored.span_attributes["llm.token_count.prompt"] is None


@pytest.mark.django_db
@pytest.mark.parametrize("key,field", TOKEN_COUNT_KEYS)
def test_the_batch_converter_refuses_a_token_count_that_is_not_a_number(
    organization, workspace, key, field
):
    project = _project(organization, workspace, redaction=False)
    data = _with_token_count(project, key)
    organization_id = str(organization.id)
    projects = {(project.name, organization_id, "observe"): project}

    with pytest.raises(NumberFieldError) as raised:
        _convert_single_span(data, projects, {}, organization_id)

    assert str(raised.value) == f"{field} must be a number"


@pytest.mark.django_db
def test_the_endpoint_answers_a_payload_error_with_fixed_text(
    auth_client, organization, workspace
):
    """Conversion wraps the text of any error, which can quote the request."""
    payload = [_span(_project(organization, workspace, redaction=False))]

    with mock.patch(
        f"{VIEW}.prepare_otel_span", side_effect=ValueError(f"cannot read {EMAIL}")
    ):
        response = auth_client.post(SINGLE_SPAN_INGEST, payload, format="json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    body = json.dumps(response.json())
    assert PAYLOAD_UNREADABLE in body
    assert EMAIL not in body


@pytest.mark.django_db
@pytest.mark.parametrize("redaction", [True, False])
@pytest.mark.parametrize("events", _EVENTS_OF_ANOTHER_TYPE)
def test_events_that_are_not_a_list_are_refused_for_every_project(
    organization, user, workspace, engines, redaction, events
):
    project = _project(organization, workspace, redaction=redaction)
    data = _span(project)
    data["events"] = events

    with pytest.raises(ValueError, match=EVENTS_NOT_A_LIST) as raised:
        create_single_otel_span(
            data, str(organization.id), str(user.id), str(workspace.id)
        )

    assert EMAIL not in str(raised.value)
    assert not ObservationSpan.objects.filter(id=data["span_id"]).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("events", _EVENTS_OF_ANOTHER_TYPE)
def test_the_batch_converter_refuses_events_that_are_not_a_list(
    organization, workspace, events
):
    project = _project(organization, workspace, redaction=False)
    data = _span(project)
    data["events"] = events
    organization_id = str(organization.id)
    projects = {(project.name, organization_id, "observe"): project}

    with pytest.raises(ValueError, match=EVENTS_NOT_A_LIST):
        _convert_single_span(data, projects, {}, organization_id)


@pytest.mark.django_db
def test_the_endpoint_refuses_events_that_are_not_a_list_with_fixed_text(
    auth_client, organization, workspace
):
    payload = [_span(_project(organization, workspace, redaction=False))]
    payload[0]["events"] = f"Failed for {EMAIL}"

    response = auth_client.post(SINGLE_SPAN_INGEST, payload, format="json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    body = json.dumps(response.json())
    assert PAYLOAD_UNREADABLE in body
    assert EMAIL not in body
    assert not ObservationSpan.objects.filter(id=payload[0]["span_id"]).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("redaction", [True, False])
def test_name_status_message_and_metadata_are_tokens_only_when_redacting(
    organization, user, workspace, engines, redaction
):
    """Conversion stores these top-level fields in their columns as they reach
    it; bulk create scrubs the same columns whole."""
    project = _project(organization, workspace, redaction=redaction)
    data = _span(project)
    data["name"] = f"call for {EMAIL}"
    data["status_message"] = f"Failed for {EMAIL}"
    data["metadata"] = {"contact": f"Write to {EMAIL}"}

    span = create_single_otel_span(
        data, str(organization.id), str(user.id), str(workspace.id)
    )
    span.refresh_from_db()

    value = TOKEN if redaction else EMAIL
    assert span.name == f"call for {value}"
    assert span.status_message == f"Failed for {value}"
    assert span.metadata == {"contact": f"Write to {value}"}


@pytest.mark.django_db
@pytest.mark.parametrize("redaction", [True, False])
def test_the_metadata_attribute_is_a_token_only_when_redacting(
    organization, user, workspace, engines, redaction
):
    """Without top-level metadata, conversion stores this attribute as the
    metadata column; it is not a content key of the batch scrubber."""
    project = _project(organization, workspace, redaction=redaction)
    data = _span(project)
    data["attributes"]["metadata"] = f"Write to {EMAIL}"

    span = create_single_otel_span(
        data, str(organization.id), str(user.id), str(workspace.id)
    )
    span.refresh_from_db()

    value = TOKEN if redaction else EMAIL
    assert span.metadata == f"Write to {value}"
    assert span.span_attributes["metadata"] == f"Write to {value}"


# --- Converted fields, links and nested content keys --------------------------


def _bulk_stored(project, field, value):
    """What bulk create stores in *field* of a span of *project* sent with
    *value*: the result of its own row scrubber."""
    row = {"project": project, field: value}
    scrub_pii_in_span_rows([row])
    return row[field]


def _args(organization, user, workspace):
    return str(organization.id), str(user.id), str(workspace.id)


# Each stored field conversion fills from the payload: the payload's top-level
# keys and attributes that carry a value for it, and that value as bulk create
# receives it in the field.
CONVERTED_FIELDS = [
    ("id", {"span_id": f"span:{EMAIL}"}, {}, f"span:{EMAIL}"),
    ("parent_span_id", {"parent_id": f"parent:{EMAIL}"}, {}, f"parent:{EMAIL}"),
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
    (
        "operation_name",
        {},
        {"gen_ai.operation.name": f"chat for {EMAIL}"},
        f"chat for {EMAIL}",
    ),
    (
        "model_parameters",
        {},
        {"gen_ai.request.parameters": {"user": EMAIL}},
        {"user": EMAIL},
    ),
    ("tags", {}, {"tag.tags": ["chat", f"owner {EMAIL}"]}, ["chat", f"owner {EMAIL}"]),
    ("input", {}, {"input.value": f"Contact {EMAIL}"}, f"Contact {EMAIL}"),
    ("output", {}, {"output.value": f"Reply to {EMAIL}"}, f"Reply to {EMAIL}"),
    ("status", {"status": "ERROR"}, {}, "ERROR"),
]


@pytest.mark.django_db
@pytest.mark.parametrize("redaction", [True, False])
@pytest.mark.parametrize("field,top,attrs,sent", CONVERTED_FIELDS)
def test_each_converted_field_is_stored_as_bulk_create_stores_it(
    organization, user, workspace, engines, redaction, field, top, attrs, sent
):
    """In a redacting project the single span stores what bulk create's row
    scrubber stores for the same value: a keyed token in an id, a token in the
    other text, a checked choice as sent. Otherwise the value is stored as sent."""
    project = _project(organization, workspace, redaction=redaction)
    data = _span(project)
    data.update(top)
    data["attributes"].update(attrs)

    span = create_single_otel_span(data, *_args(organization, user, workspace))
    span.refresh_from_db()

    expected = _bulk_stored(project, field, sent)
    assert getattr(span, field) == expected
    if redaction:
        assert EMAIL not in json.dumps(expected)
    else:
        assert expected == sent


@pytest.mark.django_db
def test_a_status_outside_its_choices_is_refused_when_redacting(
    organization, user, workspace, engines
):
    """As on bulk create; nothing of the span is stored."""
    data = _span(_project(organization, workspace, redaction=True))
    data["status"] = "DONE"

    with pytest.raises(SpanFieldValueError, match="status"):
        create_single_otel_span(data, *_args(organization, user, workspace))

    engines.assert_not_called()
    assert not ObservationSpan.objects.filter(id=data["span_id"]).exists()


@pytest.mark.django_db
def test_a_status_outside_its_choices_is_stored_as_sent_without_redaction(
    organization, user, workspace, engines
):
    data = _span(_project(organization, workspace, redaction=False))
    data["status"] = "DONE"

    span = create_single_otel_span(data, *_args(organization, user, workspace))
    span.refresh_from_db()

    assert span.status == "DONE"


@pytest.mark.django_db
def test_the_endpoint_refuses_such_a_status_naming_only_the_field(
    auth_client, organization, workspace, engines
):
    payload = [_span(_project(organization, workspace, redaction=True))]
    payload[0]["status"] = f"DONE {EMAIL}"

    with capture_logs() as logs:
        response = auth_client.post(SINGLE_SPAN_INGEST, payload, format="json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    body = json.dumps(response.json())
    assert "status is not one of its accepted values" in body
    assert EMAIL not in body
    assert EMAIL not in json.dumps(logs, default=str)
    assert not ObservationSpan.objects.filter(id=payload[0]["span_id"]).exists()


@pytest.mark.django_db
def test_a_child_sent_as_a_single_span_names_a_parent_stored_by_bulk_create(
    auth_client, organization, user, workspace, engines
):
    """Both paths give an id the same keyed token, so the link holds across them."""
    project = _project(organization, workspace, redaction=True)
    trace = Trace.objects.create(project=project)
    parent_id = f"span:{EMAIL}"
    parent = {
        "id": parent_id,
        "project": str(project.id),
        "trace": str(trace.id),
        "name": "parent",
        "observation_type": "chain",
    }
    response = auth_client.post(
        BULK_INGEST, {"observation_spans": [parent]}, format="json"
    )
    assert response.status_code == 200, response.content
    child = _span(project)
    child["trace_id"] = trace.id.hex
    child["parent_id"] = parent_id

    span = create_single_otel_span(child, *_args(organization, user, workspace))
    span.refresh_from_db()

    stored_parent_id = f"span:{expected_id_token(project, EMAIL)}"
    assert ObservationSpan.objects.filter(id=stored_parent_id, trace=trace).exists()
    assert span.parent_span_id == stored_parent_id
    assert span.trace_id == trace.id


@pytest.mark.django_db
def test_a_parent_and_its_child_sent_as_single_spans_stay_linked(
    organization, user, workspace, engines
):
    project = _project(organization, workspace, redaction=True)
    parent = _span(project)
    parent["span_id"] = f"span:{EMAIL}"
    child = _span(project)
    child["trace_id"] = parent["trace_id"]
    child["parent_id"] = parent["span_id"]
    args = _args(organization, user, workspace)

    stored_parent = create_single_otel_span(parent, *args)
    stored_child = create_single_otel_span(child, *args)

    stored_parent_id = f"span:{expected_id_token(project, EMAIL)}"
    assert stored_parent.id == stored_parent_id
    assert stored_parent.parent_span_id is None
    assert stored_child.parent_span_id == stored_parent_id
    assert stored_child.trace_id == stored_parent.trace_id


# A card number that passes the checksum, written in decimal digits only.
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


@pytest.mark.django_db
def test_a_child_sent_as_a_single_span_names_a_hex_parent_stored_by_bulk_create(
    auth_client, organization, user, workspace, engines
):
    """Bulk create keeps an id written as OTel writes one, as this path does, even
    where the analyser reads a card number in its digits, so the link holds
    across them."""
    pii_scrubber._analyzer.analyze.side_effect = _find_card_too
    project = _project(organization, workspace, redaction=True)
    trace = Trace.objects.create(project=project)
    parent_id = f"{CARD_DIGITS}00f067aa0ba902b7"
    parent = {
        "id": parent_id,
        "project": str(project.id),
        "trace": str(trace.id),
        "name": "parent",
        "observation_type": "chain",
    }
    response = auth_client.post(
        BULK_INGEST, {"observation_spans": [parent]}, format="json"
    )
    assert response.status_code == 200, response.content
    child = _span(project)
    child["trace_id"] = trace.id.hex
    child["parent_id"] = parent_id

    span = create_single_otel_span(child, *_args(organization, user, workspace))
    span.refresh_from_db()

    assert ObservationSpan.objects.filter(id=parent_id, trace=trace).exists()
    assert span.parent_span_id == parent_id
    assert span.trace_id == trace.id


def _link(attributes):
    """A link to another span, with *attributes*."""
    return {
        "trace_id": uuid.uuid4().hex,
        "span_id": uuid.uuid4().hex[:16],
        "attributes": attributes,
    }


@pytest.mark.django_db
@pytest.mark.parametrize("redaction", [True, False])
def test_link_attributes_get_the_span_attribute_rule_only_when_redacting(
    organization, user, workspace, engines, redaction
):
    """Bulk create's rule for span attributes: the value of a content key, also
    one nested in another key's value, is scrubbed, and other values are kept.
    Conversion keeps only listed link attribute keys, none of them a content key,
    and stores JSON text of an object as the object."""
    project = _project(organization, workspace, redaction=redaction)
    data = _span(project)
    nested = {"query": f"Contact {EMAIL}", "note": f"turn of {EMAIL}"}
    plain = f"turn-{EMAIL}"
    attributes = {
        "fi.agent.turn.id": json.dumps(nested),
        "fi.agent.caused_by.work_id": plain,
    }
    data["links"] = [_link(attributes)]

    span = create_single_otel_span(data, *_args(organization, user, workspace))
    span.refresh_from_db()

    (link,) = span.span_attributes["fi.otel.links"]
    value = TOKEN if redaction else EMAIL
    assert link["attributes"] == {
        "fi.agent.turn.id": {"query": f"Contact {value}", "note": f"turn of {EMAIL}"},
        "fi.agent.caused_by.work_id": plain,
    }


# A span id written as OTel writes one, with a letter among its hex digits.
HEX_SPAN_ID = "00f067aa0ba902b7"


@pytest.mark.django_db
@pytest.mark.parametrize("redaction", [True, False])
def test_a_link_names_a_span_of_decimal_digits_by_the_id_it_is_stored_under(
    organization, user, workspace, engines, redaction
):
    """A span id of decimal digits only could be a card number, so a redacting
    project stores it as a keyed token, and a link to that span from another
    span holds the same token: the link still names it, and the digits are
    stored nowhere else. A link's trace id is kept as sent, as the span's trace
    id is, even one of decimal digits holding a card number. A linked id
    written as OTel writes one is kept. Another project stores every id as
    sent."""
    pii_scrubber._analyzer.analyze.side_effect = _find_card_too
    project = _project(organization, workspace, redaction=redaction)
    target = _span(project)
    target["span_id"] = CARD_DIGITS
    source = _span(project)
    source["links"] = [
        {"trace_id": target["trace_id"], "span_id": CARD_DIGITS, "attributes": {}},
        {"trace_id": uuid.uuid4().hex, "span_id": HEX_SPAN_ID, "attributes": {}},
        {"trace_id": CARD_DIGITS * 2, "span_id": HEX_SPAN_ID, "attributes": {}},
    ]

    linked = create_single_otel_span(target, *_args(organization, user, workspace))
    span = create_single_otel_span(source, *_args(organization, user, workspace))
    linked.refresh_from_db()
    span.refresh_from_db()

    links = span.span_attributes["fi.otel.links"]
    assert span.eval_attributes["fi.otel.links"] == links
    to_target, to_hex, in_decimal_trace = links
    assert to_target["span_id"] == linked.id
    assert to_target["trace_id"] == target["trace_id"]
    assert to_hex["span_id"] == HEX_SPAN_ID
    assert in_decimal_trace["span_id"] == HEX_SPAN_ID
    assert in_decimal_trace["trace_id"] == CARD_DIGITS * 2
    if redaction:
        assert re.fullmatch(r"<CREDIT_CARD:[0-9a-f]{12}>", linked.id)
        stored = [
            linked.id,
            linked.span_attributes,
            linked.eval_attributes,
            span.span_attributes,
            span.eval_attributes,
        ]
        # The kept trace id is the one copy of the digits.
        text = json.dumps(stored, default=str).replace(CARD_DIGITS * 2, "")
        assert CARD_DIGITS not in text
    else:
        assert linked.id == CARD_DIGITS


# A content key nested in an attribute's value, with this many dicts on the way;
# the last is past the walk's bound, where the whole value is scrubbed.
NESTED_DEPTHS = [(1, False), (3, False), (12, True)]


def _nested(depth, query, note):
    """*query* under the content key ``query`` and *note* under a key that is not
    one, side by side, *depth* dicts deep in an attribute's value."""
    value = {"query": query, "note": note}
    for _level in range(depth - 1):
        value = {"level": value}
    return value


@pytest.mark.django_db
@pytest.mark.parametrize("redaction", [True, False])
@pytest.mark.parametrize("encoded", [False, True])
@pytest.mark.parametrize("depth,whole", NESTED_DEPTHS)
def test_a_nested_content_key_is_a_token_only_when_redacting(
    organization, user, workspace, engines, redaction, encoded, depth, whole
):
    """Within the bound only the content key's value is scrubbed; past it, every
    value. Conversion stores JSON text of an object as the object."""
    project = _project(organization, workspace, redaction=redaction)
    data = _span(project)
    value = f"Contact {EMAIL}"
    sent = _nested(depth, value, value)
    data["attributes"]["app.payload"] = json.dumps(sent) if encoded else sent

    span = create_single_otel_span(data, *_args(organization, user, workspace))
    span.refresh_from_db()

    token = f"Contact {TOKEN}"
    expected = _nested(depth, token, token if whole else value)
    stored = expected if redaction else sent
    assert span.span_attributes["app.payload"] == stored
    assert span.eval_attributes["app.payload"] == stored


# --- The end user ---------------------------------------------------------------


def _with_end_user(project, user_id, metadata=None):
    """A span naming an end user by *user_id*, with *metadata*."""
    data = _span(project)
    data["attributes"]["user.id"] = user_id
    if metadata is not None:
        data["attributes"]["user.metadata"] = metadata
    return data


@pytest.mark.django_db
@pytest.mark.parametrize("redaction", [True, False])
@pytest.mark.parametrize("secret", ["", TEST_ID_TOKEN_SECRET], ids=["plain", "keyed"])
def test_the_end_user_id_and_metadata_are_tokens_only_when_redacting(
    organization, user, workspace, engines, redaction, secret
):
    """Where they are stored: the span's attributes, and the end user row written
    to the analytics store, whose id is derived from the stored user id."""
    project = _project(organization, workspace, redaction=redaction)
    data = _with_end_user(project, f"user:{EMAIL}", {"contact": EMAIL})

    with (
        override_settings(ID_TOKEN_SECRET=secret),
        mock.patch.object(
            otel_span_module, "CuratedEndUser", wraps=CuratedEndUser
        ) as curated,
    ):
        span = create_single_otel_span(data, *_args(organization, user, workspace))
    span.refresh_from_db()

    token = expected_id_token(project, EMAIL) if secret else TOKEN
    value = token if redaction else EMAIL
    user_id = f"user:{value}"
    metadata = {"contact": TOKEN if redaction else EMAIL}
    assert span.span_attributes["user.id"] == user_id
    assert span.span_attributes["user.metadata"] == metadata
    assert span.eval_attributes["user.id"] == user_id
    if redaction and not secret:
        # Every user's id becomes the same plain token: no end user is kept.
        curated.assert_not_called()
        assert span.end_user_id is None
        return
    row = curated.call_args.kwargs
    assert row["user_id"] == user_id
    assert row["metadata"] == metadata
    end_user_id = deterministic_end_user_id(
        project.id, str(organization.id), user_id, None
    )
    assert row["end_user_id"] == end_user_id
    assert str(span.end_user_id) == str(end_user_id)


@pytest.mark.django_db
@pytest.mark.parametrize("secret", ["", TEST_ID_TOKEN_SECRET], ids=["plain", "keyed"])
def test_redacted_user_ids_keep_end_users_only_with_a_key(
    organization, user, workspace, engines, secret
):
    """Two users whose ids redaction changes. Without a key both become the same
    plain token, so neither span keeps an end user and no end user row is
    written; with a key each span keeps its own end user."""
    project = _project(organization, workspace, redaction=True)
    args = _args(organization, user, workspace)

    with (
        override_settings(ID_TOKEN_SECRET=secret),
        mock.patch.object(
            otel_span_module, "CuratedEndUser", wraps=CuratedEndUser
        ) as curated,
        capture_logs() as logs,
    ):
        spans = [
            create_single_otel_span(_with_end_user(project, email), *args)
            for email in (EMAIL, EMAIL_2)
        ]

    drops = [entry for entry in logs if entry["event"] == "span_end_user_dropped"]
    if not secret:
        curated.assert_not_called()
        for span in spans:
            span.refresh_from_db()
            assert span.end_user_id is None
            assert span.span_attributes["user.id"] == TOKEN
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
            * 2
        )
        return
    identities = [
        deterministic_end_user_id(
            project.id, str(organization.id), expected_id_token(project, email), None
        )
        for email in (EMAIL, EMAIL_2)
    ]
    assert identities[0] != identities[1]
    assert [call.kwargs["end_user_id"] for call in curated.call_args_list] == (
        identities
    )
    assert [str(span.end_user_id) for span in spans] == [
        str(identity) for identity in identities
    ]
    assert drops == []


@pytest.mark.django_db
@override_settings(ID_TOKEN_SECRET="")
def test_a_plain_user_id_left_as_sent_keeps_its_end_user(
    organization, user, workspace, engines
):
    project = _project(organization, workspace, redaction=True)

    with (
        mock.patch.object(
            otel_span_module, "CuratedEndUser", wraps=CuratedEndUser
        ) as curated,
        capture_logs() as logs,
    ):
        span = create_single_otel_span(
            _with_end_user(project, "customer-42"),
            *_args(organization, user, workspace),
        )

    end_user_id = deterministic_end_user_id(
        project.id, str(organization.id), "customer-42", None
    )
    assert curated.call_args.kwargs["end_user_id"] == end_user_id
    assert str(span.end_user_id) == str(end_user_id)
    assert not [e for e in logs if e["event"] == "span_end_user_dropped"]


@pytest.mark.django_db
@pytest.mark.parametrize("key", ["user.id.hash", "langfuse.user.id"])
@pytest.mark.parametrize("secret", ["", TEST_ID_TOKEN_SECRET], ids=["plain", "keyed"])
def test_a_redacted_hash_or_alias_keeps_the_end_user_only_with_a_key(
    organization, user, workspace, engines, key, secret
):
    """The hash and the Langfuse alias are end user ids too. A span whose
    user.id is left as sent, but whose *key* redaction changed, keeps no end
    user without a key; with a key it keeps the one its user.id names."""
    project = _project(organization, workspace, redaction=True)
    data = _with_end_user(project, "customer-42")
    data["attributes"][key] = f"id:{EMAIL}"

    with (
        override_settings(ID_TOKEN_SECRET=secret),
        mock.patch.object(
            otel_span_module, "CuratedEndUser", wraps=CuratedEndUser
        ) as curated,
        capture_logs() as logs,
    ):
        span = create_single_otel_span(data, *_args(organization, user, workspace))
    span.refresh_from_db()

    token = expected_id_token(project, EMAIL) if secret else TOKEN
    assert span.span_attributes["user.id"] == "customer-42"
    assert span.span_attributes[key] == f"id:{token}"
    drops = [entry for entry in logs if entry["event"] == "span_end_user_dropped"]
    if not secret:
        curated.assert_not_called()
        assert span.end_user_id is None
        assert drops == [
            {
                "event": "span_end_user_dropped",
                "log_level": "warning",
                "project_id": str(project.pk),
                "reason": "end_user_id_redacted",
            }
        ]
        return
    end_user_id = deterministic_end_user_id(
        project.id, str(organization.id), "customer-42", None
    )
    assert curated.call_args.kwargs["end_user_id"] == end_user_id
    assert str(span.end_user_id) == str(end_user_id)
    assert drops == []


@pytest.mark.django_db
def test_end_users_stay_one_per_user_when_redacting(
    organization, user, workspace, engines
):
    """The users list groups spans by the end user id, and its filter matches the
    stored user id: the same user keeps one id and one token across requests, and
    two users keep two."""
    project = _project(organization, workspace, redaction=True)
    args = _args(organization, user, workspace)

    first = create_single_otel_span(_with_end_user(project, EMAIL), *args)
    again = create_single_otel_span(_with_end_user(project, EMAIL), *args)
    other = create_single_otel_span(_with_end_user(project, EMAIL_2), *args)

    assert first.end_user_id is not None
    assert first.end_user_id == again.end_user_id
    assert first.end_user_id != other.end_user_id
    assert first.span_attributes["user.id"] == expected_id_token(project, EMAIL)
    assert other.span_attributes["user.id"] == expected_id_token(project, EMAIL_2)


@pytest.mark.django_db
def test_the_user_id_hash_gets_a_keyed_token_the_same_across_spans(
    organization, user, workspace, engines
):
    """The hash is an end user id too: where the span's attributes and the end
    user row store it, a value found in it becomes a keyed token, the same for
    the same value and different for another. The end user's id is derived from
    the stored user id, after the scrub."""
    project = _project(organization, workspace, redaction=True)
    args = _args(organization, user, workspace)
    sent = [(EMAIL, f"hash:{EMAIL}"), (EMAIL, f"hash:{EMAIL}"), (EMAIL, EMAIL_2)]

    stored = []
    with mock.patch.object(
        otel_span_module, "CuratedEndUser", wraps=CuratedEndUser
    ) as curated:
        for user_id, user_id_hash in sent:
            data = _with_end_user(project, user_id)
            data["attributes"]["user.id.hash"] = user_id_hash
            stored.append(create_single_otel_span(data, *args))
    rows = [call.kwargs for call in curated.call_args_list]

    token = expected_id_token(project, EMAIL)
    hashes = [f"hash:{token}", f"hash:{token}", expected_id_token(project, EMAIL_2)]
    for span, row, expected in zip(stored, rows, hashes, strict=True):
        span.refresh_from_db()
        assert span.span_attributes["user.id.hash"] == expected
        assert span.eval_attributes["user.id.hash"] == expected
        assert row["user_id_hash"] == expected
        assert row["user_id"] == token
        end_user_id = deterministic_end_user_id(
            project.id, str(organization.id), token, None
        )
        assert row["end_user_id"] == end_user_id
        assert str(span.end_user_id) == str(end_user_id)
    assert EMAIL not in json.dumps(rows, default=str)
    assert EMAIL_2 not in json.dumps(rows, default=str)


# --- The attributes the scrubbed columns are read from ---------------------------

# Each column conversion fills from an attribute, that attribute, and the value
# sent in it.
COLUMN_SOURCES = [
    ("model", "llm.model_name", f"model for {EMAIL}"),
    ("provider", "llm.system", f"vendor for {EMAIL}"),
    ("operation_name", "gen_ai.operation.name", f"chat for {EMAIL}"),
    ("model_parameters", "gen_ai.request.parameters", {"user": EMAIL}),
    ("tags", "tag.tags", ["chat", f"owner {EMAIL}"]),
]


@pytest.mark.django_db
@pytest.mark.parametrize("redaction", [True, False])
def test_each_column_and_the_attribute_it_is_read_from_agree(
    organization, user, workspace, engines, redaction
):
    """A redacting project stores the same token in both, so no copy of the
    value is left in the attributes; another project stores the value in both."""
    project = _project(organization, workspace, redaction=redaction)
    data = _span(project)
    data["attributes"].update({key: sent for _column, key, sent in COLUMN_SOURCES})

    span = create_single_otel_span(data, *_args(organization, user, workspace))
    span.refresh_from_db()

    for column, key, sent in COLUMN_SOURCES:
        stored = getattr(span, column)
        assert span.span_attributes[key] == stored, column
        assert span.eval_attributes[key] == stored, column
        if redaction:
            assert EMAIL not in json.dumps(stored), column
        else:
            assert stored == sent, column


@pytest.mark.django_db
@pytest.mark.parametrize("via_endpoint", [True, False])
def test_single_spans_store_custom_cost_separately_from_the_display_model(
    trace_write_client, organization, workspace, user, engines, via_endpoint
):
    project = _project(organization, workspace, redaction=True)
    payload = []
    for email, rate in ((EMAIL, 2.5), (EMAIL_2, 7.0)):
        model = f"custom:{email}"
        CustomAIModel.objects.create(
            organization=organization,
            workspace=workspace,
            user=user,
            provider="openai",
            user_model_id=model,
            input_token_cost=rate,
            output_token_cost=0,
        )
        data = _span(project)
        data["attributes"].update(
            {"llm.model_name": model, "llm.token_count.prompt": 1_000_000}
        )
        payload.append(data)

    if via_endpoint:
        with mock.patch.object(concurrent.futures, "ThreadPoolExecutor", _InlinePool):
            response = trace_write_client.post(
                SINGLE_SPAN_INGEST, payload, format="json"
            )
        assert response.status_code == 201, response.content
    else:
        for data in payload:
            create_single_otel_span(data, *_args(organization, user, workspace))

    for data, rate in zip(payload, (2.5, 7.0), strict=True):
        stored = ObservationSpan.no_workspace_objects.get(id=data["span_id"])
        assert stored.cost == pytest.approx(rate)
        assert stored.model == f"custom:{TOKEN}"
        for attributes in (stored.span_attributes, stored.eval_attributes):
            assert attributes["llm.model_name"] == stored.model
            assert EMAIL not in json.dumps(attributes)
            assert EMAIL_2 not in json.dumps(attributes)


@pytest.mark.django_db
def test_single_span_pricing_failure_does_not_quote_the_lookup_key(
    organization, workspace, user, engines
):
    project = _project(organization, workspace, redaction=True)
    data = _span(project)
    model = f"{uuid.uuid4().hex}:{EMAIL}"
    data["attributes"].update({"llm.model_name": model, "llm.token_count.prompt": 1})
    # The rate read pricing makes (otel._custom_model_pricing).
    with (
        mock.patch.object(
            CustomAIModel.no_workspace_objects,
            "filter",
            side_effect=RuntimeError(model),
        ) as lookup,
        pytest.raises(ValueError) as raised,
    ):
        create_single_otel_span(data, *_args(organization, user, workspace))
    lookup.assert_called_once()
    kwargs = lookup.call_args.kwargs
    assert set(kwargs) == {"organization_id", "user_model_id"}
    assert str(kwargs["organization_id"]) == str(organization.pk)
    assert kwargs["user_model_id"] == model
    assert str(raised.value) == "The span could not be converted."
    assert raised.value.__suppress_context__
    assert not ObservationSpan.no_workspace_objects.filter(id=data["span_id"]).exists()


# Each column filled from an attribute, that attribute, and the column's length.
LONG_COLUMN_SOURCES = [
    ("model", "llm.model_name", 255),
    ("provider", "llm.system", 255),
    ("operation_name", "gen_ai.operation.name", 100),
]
# Sent in such an attribute: longer than any of those columns.
LONG_TEXT = f"{EMAIL} " + "m" * 300


@pytest.mark.django_db
@pytest.mark.parametrize("column,key,length", LONG_COLUMN_SOURCES)
def test_a_redacted_column_value_longer_than_its_column_is_cut_and_stored(
    organization, user, workspace, engines, column, key, length
):
    """The attribute scrub already put the token in, so the scrub after
    conversion changes nothing; the column is still cut to its length and the
    span is stored. The attribute keeps the whole redacted text."""
    project = _project(organization, workspace, redaction=True)
    data = _span(project)
    data["attributes"][key] = LONG_TEXT

    span = create_single_otel_span(data, *_args(organization, user, workspace))
    span.refresh_from_db()

    redacted = LONG_TEXT.replace(EMAIL, TOKEN)
    assert getattr(span, column) == redacted[:length]
    assert span.span_attributes[key] == redacted
    assert span.eval_attributes[key] == redacted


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


@pytest.mark.django_db
@pytest.mark.parametrize("redaction", [True, False])
def test_the_langfuse_model_attributes_are_tokens_only_when_redacting(
    organization, user, workspace, engines, redaction
):
    """This path runs no adapter: the Langfuse SDK's model name and request
    parameters are stored under the keys they were sent with, and no column is
    filled from them."""
    project = _project(organization, workspace, redaction=redaction)
    data = _span(project)
    data["attributes"].update(LANGFUSE_MODEL_ATTRIBUTES)

    span = create_single_otel_span(data, *_args(organization, user, workspace))
    span.refresh_from_db()

    value = TOKEN if redaction else EMAIL
    for attributes in (span.span_attributes, span.eval_attributes):
        name = attributes["langfuse.observation.model.name"]
        parameters = attributes["langfuse.observation.model.parameters"]
        assert name == f"gpt-4o {value}"
        assert _as_object(parameters) == {"user": value, "temperature": 0.2}
    if redaction:
        stored = [span.span_attributes, span.eval_attributes, span.model]
        assert EMAIL not in json.dumps(stored, default=str)


# --- Every span of a request is scrubbed before any is stored -------------------

# A value the stand-in analyzer fails on, as a broken engine would.
FAIL_MARKER = "zq7-scrub-fails"


class _InlinePool(concurrent.futures.Executor):
    """Runs each task when it is submitted, on this thread, so the endpoint's
    spans are stored in the test's transaction and in the order sent."""

    def __init__(self, *_args, **_kwargs):
        pass

    def submit(self, fn, /, *args, **kwargs):
        future: concurrent.futures.Future = concurrent.futures.Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except Exception as exc:  # noqa: BLE001 - handed to the caller
            future.set_exception(exc)
        return future


@pytest.mark.django_db
@pytest.mark.parametrize("entry", ["endpoint", "pre_scrubbed"])
def test_same_name_batch_uses_one_decision_for_content_and_ids(
    trace_write_client,
    organization,
    workspace,
    user,
    project,
    project_version,
    engines,
    entry,
):
    observe = _project(organization, workspace, redaction=True, name=project.name)
    first, second = _span(observe), _span(project)
    first["span_id"] = f"observe:{EMAIL}"
    second.update(
        span_id=f"run:{EMAIL}",
        project_type="experiment",
        project_version_id=str(project_version.pk),
    )
    for span in (first, second):
        span["attributes"]["user.id"] = EMAIL
    if entry == "pre_scrubbed":
        decisions = scrub_pii_in_otel_spans(
            [first, second], organization.pk, workspace.pk
        )
        for span in (first, second):
            create_single_otel_span(
                span, organization.pk, user.pk, workspace.pk, pii_settings=decisions
            )
    else:
        with mock.patch.object(concurrent.futures, "ThreadPoolExecutor", _InlinePool):
            response = trace_write_client.post(
                SINGLE_SPAN_INGEST, [first, second], format="json"
            )
        assert response.status_code == 201, response.content
    user_ids = set()
    for owner, prefix in ((observe, "observe"), (project, "run")):
        token = expected_id_token(owner, EMAIL)
        stored = ObservationSpan.no_workspace_objects.get(
            project=owner, id=f"{prefix}:{token}"
        )
        assert stored.input == f"Contact {TOKEN}"
        assert stored.span_attributes["user.id"] == token
        assert stored.eval_attributes["user.id"] == token
        user_ids.add(stored.span_attributes["user.id"])
    assert len(user_ids) == 2


@pytest.mark.django_db
@pytest.mark.parametrize("bulk", [False, True])
def test_langfuse_attributes_in_both_stored_copies(
    trace_write_client, observe_project, session_trace, engines, bulk
):
    observe_project.metadata = {"pii_redaction_enabled": True}
    observe_project.save(update_fields=["metadata"])
    attributes = {
        "langfuse.observation.type": "generation",
        "langfuse.environment": f"test for {EMAIL}",
        "langfuse.trace.tags": [EMAIL],
        "langfuse.trace.name": f"chat for {EMAIL}",
        "langfuse.user.id": EMAIL,
    }
    if bulk:
        row = {
            "id": "langfuse-attributes",
            "project": str(observe_project.pk),
            "trace": str(session_trace.pk),
            "name": "chat",
            "observation_type": "llm",
            "span_attributes": attributes,
            "eval_attributes": attributes,
        }
        response = trace_write_client.post(
            BULK_INGEST, {"observation_spans": [row]}, format="json"
        )
        assert response.status_code == 200, response.content
    else:
        row = _span(observe_project)
        row.update(attributes=attributes, span_id="langfuse-attributes")
        with mock.patch.object(concurrent.futures, "ThreadPoolExecutor", _InlinePool):
            response = trace_write_client.post(SINGLE_SPAN_INGEST, [row], format="json")
        assert response.status_code == 201, response.content
    stored = ObservationSpan.no_workspace_objects.get(id="langfuse-attributes")
    for attrs in (stored.span_attributes, stored.eval_attributes):
        assert attrs["langfuse.user.id"] == expected_id_token(observe_project, EMAIL)
        assert attrs["langfuse.trace.tags"] == [TOKEN]
        assert attrs["langfuse.trace.name"] == f"chat for {TOKEN}"
        assert attrs["langfuse.environment"] == f"test for {TOKEN}"


@pytest.mark.django_db
@override_settings(ID_TOKEN_SECRET="")
def test_plain_id_refusals_preserve_ordinary_prepared_spans(
    trace_write_client, organization, workspace, engines
):
    first_project = _project(organization, workspace, redaction=False)
    project = _project(organization, workspace, redaction=True)
    spans = [_span(first_project)]
    spans.extend({**_span(project), "span_id": raw} for raw in (EMAIL, EMAIL_2))
    with (
        mock.patch.object(concurrent.futures, "ThreadPoolExecutor", _InlinePool),
        capture_logs() as logs,
    ):
        response = trace_write_client.post(SINGLE_SPAN_INGEST, spans, format="json")

    assert_collision_logged(logs, project, EMAIL, EMAIL_2, count=2)
    assert response.status_code == 400, response.content
    written = ObservationSpan.all_objects.filter(project__in=[first_project, project])
    assert list(written.values_list("id", flat=True)) == [spans[0]["span_id"]]


@pytest.mark.django_db
@pytest.mark.parametrize("with_live_span", [False, True])
def test_ineligible_keyed_span_is_not_counted_as_an_id_refusal(
    trace_write_client, organization, workspace, engines, with_live_span
):
    project = _project(organization, workspace, redaction=True)
    deleted = Trace.objects.create(project=project, deleted=True)
    token = expected_id_token(project, EMAIL)
    skipped = {**_span(project), "span_id": token, "trace_id": deleted.pk.hex}
    batch = [skipped]
    if with_live_span:
        batch.append({**_span(project), "span_id": EMAIL})
    with (
        mock.patch.object(concurrent.futures, "ThreadPoolExecutor", _InlinePool),
        capture_logs() as logs,
    ):
        response = trace_write_client.post(SINGLE_SPAN_INGEST, batch, format="json")
    assert response.status_code == 400, response.content
    assert_collision_logged(logs, project, EMAIL, token, count=0)
    stored = ObservationSpan.all_objects.filter(project=project)
    if with_live_span:
        assert stored.get(pk=token).trace_id == uuid.UUID(batch[1]["trace_id"])
    else:
        assert not stored.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("mode", ["plain", "keyed", "literal"])
def test_two_requests_preserve_first_span_and_report_refusal(
    trace_write_client, organization, workspace, engines, mode
):
    project = _project(organization, workspace, redaction=True)
    first = _span(project)
    first["span_id"] = "ordinary" if mode == "plain" else EMAIL
    token = expected_id_token(project, EMAIL)
    second = {**first, "name": "different"}
    second["span_id"] = token if mode == "literal" else EMAIL
    secret = "" if mode == "plain" else TEST_ID_TOKEN_SECRET
    with (
        override_settings(ID_TOKEN_SECRET=secret),
        mock.patch.object(concurrent.futures, "ThreadPoolExecutor", _InlinePool),
    ):
        response = trace_write_client.post(SINGLE_SPAN_INGEST, [first], format="json")
        assert response.status_code == 201, response.content
        with capture_logs() as logs:
            response = trace_write_client.post(
                SINGLE_SPAN_INGEST, [second], format="json"
            )
    assert response.status_code == 400, response.content
    assert b"Span ids must remain distinct" in response.content
    assert_collision_logged(logs, project, EMAIL, token)
    stored = ObservationSpan.all_objects.get(project=project)
    assert stored.name == first["name"]
    assert stored.pk == ("ordinary" if mode == "plain" else token)


@pytest.mark.django_db
def test_a_span_whose_scrub_fails_after_conversion_stores_no_span_of_the_request(
    auth_client, organization, workspace, engines
):
    """The third span's id cannot be scanned. Every span is converted and
    scrubbed before the first is stored, so the two before it are not stored
    either, as the answer says."""
    project = _project(organization, workspace, redaction=True)
    payload = [_span(project) for _ in range(3)]
    payload[2]["span_id"] = f"span-{FAIL_MARKER}"

    def find(*, text, **kwargs):
        if FAIL_MARKER in text:
            raise RuntimeError("analyzer failure")
        return _find(text=text, **kwargs)

    pii_scrubber._analyzer.analyze.side_effect = find
    with mock.patch.object(concurrent.futures, "ThreadPoolExecutor", _InlinePool):
        response = auth_client.post(SINGLE_SPAN_INGEST, payload, format="json")

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    span_ids = [span["span_id"] for span in payload]
    trace_ids = [uuid.UUID(span["trace_id"]) for span in payload]
    assert not ObservationSpan.all_objects.filter(id__in=span_ids).exists()
    assert not Trace.all_objects.filter(id__in=trace_ids).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("order", ["fresh_first", "collision_first"])
def test_stored_id_collision_rolls_back_sibling_spans_and_traces(
    trace_write_client, organization, workspace, engines, order
):
    """When a multi-span request carries a changed primary key that collides
    with an already-stored row, sibling spans and their traces roll back too."""
    project = _project(organization, workspace, redaction=True)
    first = {**_span(project), "span_id": EMAIL}
    token = expected_id_token(project, EMAIL)
    fresh = {**_span(project), "span_id": "fresh-sibling-span"}
    colliding = {**_span(project), "span_id": EMAIL, "name": "second"}
    batch = [fresh, colliding] if order == "fresh_first" else [colliding, fresh]

    with mock.patch.object(concurrent.futures, "ThreadPoolExecutor", _InlinePool):
        seeded = trace_write_client.post(SINGLE_SPAN_INGEST, [first], format="json")
        assert seeded.status_code == 201, seeded.content
        with capture_logs() as logs:
            response = trace_write_client.post(SINGLE_SPAN_INGEST, batch, format="json")

    assert response.status_code == 400, response.content
    assert b"Span ids must remain distinct" in response.content
    assert_collision_logged(logs, project, EMAIL, token, count=1)
    stored_spans = list(
        ObservationSpan.all_objects.filter(project=project).values_list("pk", flat=True)
    )
    assert stored_spans == [token]
    assert not Trace.all_objects.filter(id=uuid.UUID(fresh["trace_id"])).exists()
    assert not Trace.all_objects.filter(id=uuid.UUID(colliding["trace_id"])).exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "reported_attrs,expected_cost",
    [
        ({"gen_ai.cost.total": True}, 2.5),
        ({"gen_ai.cost.total": "inf"}, 2.5),
        ({"gen_ai.cost.total": "-inf"}, 2.5),
        ({"gen_ai.cost.total": "nan"}, 2.5),
        ({"gen_ai.cost.total": -1.5}, 2.5),
        ({"gen_ai.cost.input": True, "gen_ai.cost.output": "inf"}, 2.5),
        ({"gen_ai.cost.total": 0}, 0.0),
        ({"gen_ai.cost.input": 0, "gen_ai.cost.output": 0.0}, 0.0),
    ],
)
def test_single_span_reported_cost_validation(
    trace_write_client,
    organization,
    workspace,
    user,
    engines,
    reported_attrs,
    expected_cost,
):
    """Invalid reported costs fall back to token rates; explicit zero is kept."""
    project = _project(organization, workspace, redaction=False)
    model = f"priced-{uuid.uuid4().hex[:8]}"
    CustomAIModel.objects.create(
        organization=organization,
        workspace=workspace,
        user=user,
        provider="openai",
        user_model_id=model,
        input_token_cost=2.5,
        output_token_cost=0,
    )
    data = _span(project)
    data["attributes"].update(
        {
            "llm.model_name": model,
            "llm.token_count.prompt": 1_000_000,
            **reported_attrs,
        }
    )

    with mock.patch.object(concurrent.futures, "ThreadPoolExecutor", _InlinePool):
        response = trace_write_client.post(SINGLE_SPAN_INGEST, [data], format="json")

    assert response.status_code == 201, response.content
    stored = ObservationSpan.no_workspace_objects.get(id=data["span_id"])
    assert stored.cost == pytest.approx(expected_cost)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "returned_cost,cost_attrs,expected_cost",
    [
        (True, {}, 0.0),
        ("inf", {}, 0.0),
        (-2.0, {}, 0.0),
        (None, {"gen_ai.cost.input": True}, 2.5),
        (None, {"gen_ai.cost.input": "inf"}, 2.5),
        (None, {"gen_ai.cost.input": -1.0}, 2.5),
        (None, {"gen_ai.cost.input": 0}, 0.0),
    ],
)
def test_otel_conversion_cost_fallback_rejects_boolean_and_nonfinite(
    organization, workspace, user, engines, returned_cost, cost_attrs, expected_cost
):
    """The post-calculate_cost conversion fallback rejects booleans, negatives
    and non-finite values while keeping explicit reported zero."""
    project = _project(organization, workspace, redaction=False)
    model = f"fallback-{uuid.uuid4().hex[:8]}"
    CustomAIModel.objects.create(
        organization=organization,
        workspace=workspace,
        user=user,
        provider="openai",
        user_model_id=model,
        input_token_cost=2.5,
        output_token_cost=0,
    )
    data = _span(project)
    data["attributes"].update(
        {
            "llm.model_name": model,
            "llm.token_count.prompt": 1_000_000,
            **cost_attrs,
        }
    )

    with mock.patch.object(otel, "calculate_cost", return_value=returned_cost):
        converted = convert_otel_span_to_observation_span(
            data,
            organization_id=str(organization.pk),
            user_id=str(user.pk),
            workspace_id=str(workspace.pk),
        )

    assert converted["observation_span"]["cost"] == pytest.approx(expected_cost)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "route",
    [
        "single_otel_convert",
        "single_otel_store",
        "bulk_span",
        "create_span",
        "bulk_trace",
        "create_trace",
    ],
)
def test_database_outage_returns_503_envelope(
    trace_write_client, organization, workspace, engines, route
):
    """Database outages on span and trace ingestion endpoints answer 503 with
    the standard error envelope and value-free error-class logging."""
    project = _project(organization, workspace, redaction=False)
    trace = Trace.objects.create(project=project, name="existing")
    db_err = OperationalError(f"db down for {EMAIL}")

    if route == "single_otel_convert":
        url = SINGLE_SPAN_INGEST
        body = [_span(project)]
        patcher = mock.patch.object(
            otel.Project.no_workspace_objects, "get", side_effect=db_err
        )
    elif route == "single_otel_store":
        url = SINGLE_SPAN_INGEST
        body = [_span(project)]
        patcher = mock.patch.object(
            otel_span_module.Trace.all_objects, "using", side_effect=db_err
        )
    elif route == "bulk_span":
        url = BULK_INGEST
        body = {
            "observation_spans": [
                {
                    "id": "db-outage-bulk-span",
                    "project": str(project.pk),
                    "trace": str(trace.pk),
                    "observation_type": "llm",
                    "name": "bulk",
                }
            ]
        }
        patcher = mock.patch.object(
            ObservationSpan.objects, "bulk_create", side_effect=db_err
        )
    elif route == "create_span":
        url = "/tracer/observation-span/"
        body = {
            "id": "db-outage-single-span",
            "project": str(project.pk),
            "trace": str(trace.pk),
            "observation_type": "llm",
            "name": "single",
        }
        patcher = mock.patch.object(
            ObservationSpan.objects, "create", side_effect=db_err
        )
    elif route == "bulk_trace":
        url = "/tracer/trace/bulk_create/"
        body = {"traces": [{"project": str(project.pk), "name": "bulk-trace"}]}
        patcher = mock.patch.object(Trace.objects, "bulk_create", side_effect=db_err)
    else:
        url = "/tracer/trace/"
        body = {"project": str(project.pk), "name": "single-trace"}
        patcher = mock.patch.object(Trace.objects, "create", side_effect=db_err)

    with (
        mock.patch.object(concurrent.futures, "ThreadPoolExecutor", _InlinePool),
        patcher,
        capture_logs() as logs,
    ):
        response = trace_write_client.post(url, body, format="json")

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, response.content
    envelope = response.json()
    assert envelope["status"] is False
    assert envelope["code"] == "service_unavailable"
    assert envelope["type"] == "service_unavailable"
    assert envelope["detail"] == "Database temporarily unavailable."
    assert EMAIL.encode() not in response.content
    (entry,) = [
        record for record in logs if record["event"] == "api_database_unavailable"
    ]
    assert entry["error_class"] == "OperationalError"
    assert not entry.get("exc_info")
    assert EMAIL not in json.dumps(logs, default=str)
