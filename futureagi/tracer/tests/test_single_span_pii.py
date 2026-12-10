"""PII redaction on the single-span OTel ingest path (create_otel_span)."""

import json
import re
import uuid
from unittest import mock

import pytest
from rest_framework import status

from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tfc.middleware.workspace_context import set_workspace_context
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.utils import pii_scrubber
from tracer.utils.create_otel_span import (
    create_single_otel_span,
    scrub_pii_in_otel_spans,
    scrub_pii_in_span_fields,
)

SINGLE_SPAN_INGEST = "/tracer/observation-span/create_otel_span/"
EMAIL = "jane.doe@example.com"
TOKEN = "<EMAIL_ADDRESS>"
_EMAIL_PATTERN = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def _scrub(text, *, strict=False):
    """Stands in for Presidio: each email becomes its token."""
    return _EMAIL_PATTERN.sub(TOKEN, text)


@pytest.fixture
def engines():
    with (
        mock.patch.object(pii_scrubber, "_ensure_engines", return_value=True),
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


# Events that are not a list, and event attributes that are not an object.
_UNREADABLE_EVENTS = [
    f"Failed for {EMAIL}",
    {"attributes": {"exception.message": f"Failed for {EMAIL}"}},
    [{"name": "exception", "attributes": [f"Failed for {EMAIL}"]}],
    [{"name": "exception", "attributes": f"Failed for {EMAIL}"}],
]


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
@pytest.mark.parametrize(
    "project_type,redacted", [("observe", True), (None, False), ("unknown", False)]
)
def test_the_span_project_type_picks_the_project(
    organization, workspace, engines, project_type, redacted
):
    """Only the observe project redacts. A span without a known project type is
    stored in an experiment project of that name, which does not exist yet."""
    project = _project(organization, workspace, redaction=True)
    probe = _span(project)
    probe["project_type"] = project_type

    scrub_pii_in_otel_spans([probe], str(organization.id), workspace.id)

    assert (EMAIL in json.dumps(probe)) is not redacted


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
@pytest.mark.parametrize("events", _UNREADABLE_EVENTS)
def test_events_the_scrubber_cannot_read_are_left_as_sent(
    organization, workspace, engines, events
):
    """Events that are not a list, and event attributes that are not an object,
    are left for conversion, which does not store them (see
    test_events_the_scrubber_cannot_read_are_rejected)."""
    project = _project(organization, workspace, redaction=True)
    probe = _span(project)
    probe["events"] = events
    sent = json.dumps(events)

    scrub_pii_in_otel_spans([probe], str(organization.id), workspace.id)

    assert json.dumps(probe["events"]) == sent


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

    with mock.patch(
        "tracer.views.observation_span.create_single_otel_span",
        side_effect=lambda data, *args, **kwargs: mock.Mock(id=data["span_id"]),
    ) as convert:
        response = auth_client.post(SINGLE_SPAN_INGEST, payload, format="json")

    assert response.status_code == status.HTTP_201_CREATED
    (data, _organization_id, _user_id, workspace_id), kwargs = convert.call_args
    assert workspace_id == other.id
    assert kwargs == {"pii_scrubbed": True}
    assert (EMAIL in json.dumps(data)) is (redacting == "default")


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
    """The scrub leaves these shapes as sent, so a redacting project's span must
    not be stored with them. If conversion ever accepts them, it must scrub them
    first."""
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
        mock.patch("tracer.views.observation_span.create_single_otel_span") as convert,
    ):
        response = auth_client.post(SINGLE_SPAN_INGEST, payload, format="json")

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    init.assert_called()
    convert.assert_not_called()
    assert log.warning.call_args.args == ("pii_scrub_span_rejected",)
    log.exception.assert_not_called()
    assert EMAIL not in json.dumps(response.json())


def _fields():
    return {
        "input": {"text": f"Contact {EMAIL}"},
        "output": f"Reply to {EMAIL}",
        "status_message": f"Failed for {EMAIL}",
        "metadata": {"contact": EMAIL},
        "model_parameters": None,
        "span_events": [_event(f"Failed for {EMAIL}")],
    }


def test_serializer_fields_of_a_redacting_project_are_tokens(engines):
    project = mock.Mock(metadata={"pii_redaction_enabled": True})

    scrubbed = scrub_pii_in_span_fields(project, _fields())

    assert EMAIL not in json.dumps(scrubbed)
    assert scrubbed["input"] == {"text": f"Contact {TOKEN}"}
    assert scrubbed["output"] == f"Reply to {TOKEN}"
    assert scrubbed["metadata"] == {"contact": TOKEN}
    assert scrubbed["span_events"] == [_event(f"Failed for {TOKEN}")]
    assert "model_parameters" not in scrubbed


@pytest.mark.parametrize("metadata", [None, {}, {"pii_redaction_enabled": False}])
def test_serializer_fields_of_other_projects_are_not_replaced(engines, metadata):
    scrubbed = scrub_pii_in_span_fields(mock.Mock(metadata=metadata), _fields())

    engines.assert_not_called()
    assert scrubbed == {}


def test_serializer_fields_are_refused_when_engines_are_unavailable():
    project = mock.Mock(metadata={"pii_redaction_enabled": True})

    with (
        mock.patch.object(pii_scrubber, "_ensure_engines", return_value=False),
        pytest.raises(pii_scrubber.PIIScrubError),
    ):
        scrub_pii_in_span_fields(project, _fields())


@pytest.mark.django_db
def test_single_span_create_endpoint_stores_redacted_content(
    auth_client, organization, workspace, engines
):
    project = _project(organization, workspace, redaction=True)
    trace = Trace.objects.create(project=project, name="t")
    payload = {
        "id": uuid.uuid4().hex,
        "project": str(project.id),
        "trace": str(trace.id),
        "name": "root",
        "observation_type": "chain",
        "start_time": "2024-01-01T00:00:00Z",
        "end_time": "2024-01-01T00:00:01Z",
        "input": {"text": f"Contact {EMAIL}"},
        "output": {"text": f"Reply to {EMAIL}"},
        "span_events": [_event(f"Failed for {EMAIL}")],
    }

    response = auth_client.post("/tracer/observation-span/", payload, format="json")

    assert response.status_code == status.HTTP_201_CREATED
    span = ObservationSpan.objects.get(id=payload["id"])
    stored = json.dumps([span.input, span.output, span.span_events], default=str)
    assert EMAIL not in stored
    assert TOKEN in stored


def _create_payload(project, events):
    trace = Trace.objects.create(project=project, name="t")
    return {
        "id": uuid.uuid4().hex,
        "project": str(project.id),
        "trace": str(trace.id),
        "name": "root",
        "observation_type": "chain",
        "start_time": "2024-01-01T00:00:00Z",
        "end_time": "2024-01-01T00:00:01Z",
        "input": {"text": "hello"},
        "output": {"text": "world"},
        "span_events": events,
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    "events",
    [*_UNREADABLE_EVENTS, [f"Failed for {EMAIL}"], [[f"Failed for {EMAIL}"]]],
)
def test_single_span_create_refuses_unreadable_events_of_a_redacting_project(
    auth_client, organization, workspace, engines, events
):
    project = _project(organization, workspace, redaction=True)
    payload = _create_payload(project, events)

    response = auth_client.post("/tracer/observation-span/", payload, format="json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert EMAIL not in json.dumps(response.json())
    assert not ObservationSpan.objects.filter(id=payload["id"]).exists()


_FAKE = "person@example.invalid"

# Shapes the scrubber does not rewrite: data outside attribute values.
_DATA_OUTSIDE_VALUES = [
    [{"name": "exception", "message": _FAKE}],
    [{"attributes": {}, "body": {"text": _FAKE}}],
    [{"name": "exception", "attributes": {_FAKE: "x"}}],
    [{"name": {"x": _FAKE}, "attributes": {}}],
    [{"name": "Failed for " + _FAKE, "attributes": {}}],
    [{"name": "exception", "timestamp": _FAKE, "attributes": {}}],
    [{"name": "exception", "time_unix_nano": "12ab", "attributes": {}}],
]


@pytest.mark.django_db
@pytest.mark.parametrize("events", _DATA_OUTSIDE_VALUES)
def test_single_span_create_refuses_data_outside_event_attribute_values(
    auth_client, organization, workspace, engines, events
):
    project = _project(organization, workspace, redaction=True)
    payload = _create_payload(project, events)

    response = auth_client.post("/tracer/observation-span/", payload, format="json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert _FAKE not in json.dumps(response.json())
    assert not ObservationSpan.objects.filter(id=payload["id"]).exists()


@pytest.mark.django_db
def test_single_span_create_accepts_plain_string_event_times(
    auth_client, organization, workspace, engines
):
    project = _project(organization, workspace, redaction=True)
    events = [
        {
            "name": "exception",
            "timestamp": "2026-12-10T10:00:00Z",
            "time_unix_nano": "1733824800000000000",
            "attributes": {},
        }
    ]
    payload = _create_payload(project, events)

    response = auth_client.post("/tracer/observation-span/", payload, format="json")

    assert response.status_code == status.HTTP_201_CREATED
    assert ObservationSpan.objects.filter(id=payload["id"]).exists()


@pytest.mark.django_db
def test_single_span_create_redacts_an_allowed_event_value(
    auth_client, organization, workspace, engines
):
    project = _project(organization, workspace, redaction=True)
    payload = _create_payload(project, [_event(f"Failed for {_FAKE}")])

    response = auth_client.post("/tracer/observation-span/", payload, format="json")

    assert response.status_code == status.HTTP_201_CREATED
    span = ObservationSpan.objects.get(id=payload["id"])
    stored = json.dumps(span.span_events, default=str)
    assert _FAKE not in stored
    assert TOKEN in stored


@pytest.mark.django_db
def test_single_span_create_keeps_extra_event_keys_without_redaction(
    auth_client, organization, workspace, engines
):
    project = _project(organization, workspace, redaction=False)
    events = [{"name": "exception", "message": "plain text"}]
    payload = _create_payload(project, events)

    response = auth_client.post("/tracer/observation-span/", payload, format="json")

    assert response.status_code == status.HTTP_201_CREATED
    span = ObservationSpan.objects.get(id=payload["id"])
    assert span.span_events == events


@pytest.mark.django_db
def test_single_span_create_stores_a_well_formed_event_list_scrubbed(
    auth_client, organization, workspace, engines
):
    project = _project(organization, workspace, redaction=True)
    payload = _create_payload(
        project, [_event(f"Failed for {EMAIL}"), {"name": "bare"}]
    )

    response = auth_client.post("/tracer/observation-span/", payload, format="json")

    assert response.status_code == status.HTTP_201_CREATED
    span = ObservationSpan.objects.get(id=payload["id"])
    stored = json.dumps(span.span_events, default=str)
    assert EMAIL not in stored
    assert TOKEN in stored


@pytest.mark.django_db
@pytest.mark.parametrize("events", _UNREADABLE_EVENTS)
def test_single_span_create_accepts_any_events_when_redaction_is_off(
    auth_client, organization, workspace, engines, events
):
    project = _project(organization, workspace, redaction=False)
    payload = _create_payload(project, events)

    response = auth_client.post("/tracer/observation-span/", payload, format="json")

    # Whatever the serializer accepted before is still accepted, unchanged.
    assert response.status_code != status.HTTP_500_INTERNAL_SERVER_ERROR
    engines.assert_not_called()
    if response.status_code == status.HTTP_201_CREATED:
        span = ObservationSpan.objects.get(id=payload["id"])
        assert span.span_events == events


@pytest.mark.django_db
def test_single_span_create_answers_500_when_the_engine_is_unavailable(
    auth_client, organization, workspace
):
    project = _project(organization, workspace, redaction=True)
    payload = _create_payload(project, [_event("hello")])

    with mock.patch.object(pii_scrubber, "_ensure_engines", return_value=False):
        response = auth_client.post(
            "/tracer/observation-span/", payload, format="json"
        )

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert not ObservationSpan.objects.filter(id=payload["id"]).exists()
