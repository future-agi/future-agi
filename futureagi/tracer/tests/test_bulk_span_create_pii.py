"""PII redaction of spans sent to ``POST /tracer/observation-span/bulk_create/``.

Most cases post spans through the view and read back what was stored; the rest
call the row scrubber or the redaction decision directly. The scrubber runs for
real over stand-in engines that recognise only the planted email and card
number, so a test can tell a redacted value from an untouched one.
"""

import json
from types import SimpleNamespace
from unittest import mock

import pytest
from structlog.testing import capture_logs

from model_hub.models.ai_model import AIModel
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.utils import create_otel_span, pii_scrubber
from tracer.utils.attribute_accessor import get_span_attributes
from tracer.utils.pii_scrubber import PIIScrubError

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

BULK_URL = "/tracer/observation-span/bulk_create/"
OTEL_URL = "/tracer/observation-span/create_otel_span/"
EMAIL = "synthetic.person@example.test"
CARD = "4111 1111 1111 1111"
EMAIL_TOKEN = "<EMAIL_ADDRESS>"
CARD_TOKEN = "<CREDIT_CARD>"
# A value the stand-in analyzer fails on, as a broken engine would.
FAIL_MARKER = "zq7-scrub-fails"
# An inline image: a whole base64 data URI keeps its payload as sent.
IMAGE_PAYLOAD = "iVBORw0KGgoAAAANSUhEUg=="
IMAGE_DATA_URI = f"data:image/png;base64,{IMAGE_PAYLOAD}"


@pytest.fixture(autouse=True)
def _reset_engines():
    """Reset module-level singletons between tests."""
    pii_scrubber._analyzer = None
    pii_scrubber._anonymizer = None
    pii_scrubber._INIT_FAILED = False
    yield
    pii_scrubber._analyzer = None
    pii_scrubber._anonymizer = None
    pii_scrubber._INIT_FAILED = False


@pytest.fixture(autouse=True)
def _engines(monkeypatch):
    """Ready stand-in engines that recognise exactly ``EMAIL`` and ``CARD``. A
    text holding ``FAIL_MARKER`` makes the analyzer raise."""

    def find(*, text, **_kwargs):
        if FAIL_MARKER in text:
            raise RuntimeError("analyzer failure")
        return [object()] if EMAIL in text or CARD in text else []

    def anonymize(*, text, **_kwargs):
        return SimpleNamespace(
            text=text.replace(EMAIL, EMAIL_TOKEN).replace(CARD, CARD_TOKEN)
        )

    analyzer = mock.Mock()
    analyzer.analyze = mock.Mock(side_effect=find)
    anonymizer = mock.Mock()
    anonymizer.anonymize = mock.Mock(side_effect=anonymize)
    monkeypatch.setattr(pii_scrubber, "_analyzer", analyzer)
    monkeypatch.setattr(pii_scrubber, "_anonymizer", anonymizer)
    monkeypatch.setattr(pii_scrubber, "_get_operator_config", lambda: {})


def _redaction(project, enabled: bool) -> None:
    project.metadata = {**(project.metadata or {}), "pii_redaction_enabled": enabled}
    project.save()


def _span(project, trace, span_id, *, extra: str = "") -> dict:
    """One span whose every content field carries ``EMAIL`` or ``CARD``."""
    return {
        "id": span_id,
        "project": str(project.id),
        "trace": str(trace.id),
        "name": "llm-call",
        "observation_type": "llm",
        "input": {"question": f"Write to {EMAIL}{extra}"},
        "output": f"Charged card {CARD}",
        "metadata": {"contact": EMAIL, "channel": "chat"},
        "span_attributes": {
            "input.value": f"My email is {EMAIL}",
            "llm.model_name": "gpt-4o",
        },
        "resource_attributes": {"user.query": f"card {CARD}", "service.name": "svc"},
        "span_events": [
            {"name": "gen_ai.choice", "attributes": {"note": f"reply to {EMAIL}"}}
        ],
    }


def _content_fields() -> dict:
    """The other content fields of a span, each carrying ``EMAIL`` or ``CARD``."""
    return {
        "name": f"call for {EMAIL}",
        "status_message": f"failed for {EMAIL}",
        "tags": ["chat", f"owner {EMAIL}"],
        "model_parameters": {"temperature": 0.2, "user": EMAIL},
        "eval_input": [f"Write to {EMAIL}"],
        "input_images": [
            f"https://img.example.test/a.png?owner={EMAIL}",
            IMAGE_DATA_URI,
        ],
        "eval_attributes": {
            "input.value": f"card {CARD}",
            "llm.model_name": "gpt-4o",
        },
    }


def _redacted_content_fields() -> dict:
    """``_content_fields`` as redaction stores them."""
    return {
        "name": f"call for {EMAIL_TOKEN}",
        "status_message": f"failed for {EMAIL_TOKEN}",
        "tags": ["chat", f"owner {EMAIL_TOKEN}"],
        "model_parameters": {"temperature": 0.2, "user": EMAIL_TOKEN},
        "eval_input": [f"Write to {EMAIL_TOKEN}"],
        "input_images": [
            f"https://img.example.test/a.png?owner={EMAIL_TOKEN}",
            IMAGE_DATA_URI,
        ],
        "eval_attributes": {
            "input.value": f"card {CARD_TOKEN}",
            "llm.model_name": "gpt-4o",
        },
    }


# Structural fields with values no other field of ``_span`` holds.
STRUCTURAL_VALUES = {
    "parent_span_id": "synthetic-parent-7",
    "observation_type": "llm",
    "operation_name": "image_generation",
    "model": "synthetic-model-1",
    "provider": "synthetic-provider",
    "latency_ms": 120,
    "prompt_tokens": 10,
    "completion_tokens": 5,
    "total_tokens": 15,
    "response_time": 0.12,
    "status": "OK",
    "eval_id": "synthetic-eval-1",
    "semconv_source": "otel_genai",
}


def _scanned_texts() -> list[str]:
    """Every text the stand-in analyzer was asked to scan."""
    calls = pii_scrubber._analyzer.analyze.call_args_list
    return [call.kwargs["text"] for call in calls]


def _redacting_project() -> SimpleNamespace:
    """A project whose own flag turns redaction on, so no lookup is made."""
    return SimpleNamespace(
        pk="synthetic-project", metadata={"pii_redaction_enabled": True}
    )


def _post(client, spans: list[dict]):
    return client.post(BULK_URL, {"observation_spans": spans}, format="json")


def _stored(span_id: str) -> ObservationSpan:
    return ObservationSpan.no_workspace_objects.get(id=span_id)


def _stored_text(span: ObservationSpan) -> str:
    return json.dumps(
        {
            "input": span.input,
            "output": span.output,
            "metadata": span.metadata,
            "span_attributes": span.span_attributes,
            "resource_attributes": span.resource_attributes,
            "span_events": span.span_events,
        },
        default=str,
    )


def _assert_redacted(span: ObservationSpan) -> None:
    assert span.input == {"question": f"Write to {EMAIL_TOKEN}"}
    assert span.output == f"Charged card {CARD_TOKEN}"
    assert span.metadata == {"contact": EMAIL_TOKEN, "channel": "chat"}
    assert span.span_attributes == {
        "input.value": f"My email is {EMAIL_TOKEN}",
        "llm.model_name": "gpt-4o",
    }
    assert span.resource_attributes == {
        "user.query": f"card {CARD_TOKEN}",
        "service.name": "svc",
    }
    assert span.span_events == [
        {"name": "gen_ai.choice", "attributes": {"note": f"reply to {EMAIL_TOKEN}"}}
    ]
    stored = _stored_text(span)
    assert EMAIL not in stored
    assert CARD not in stored


def test_redaction_on_stores_only_tokens(auth_client, project, trace):
    _redaction(project, True)

    response = _post(auth_client, [_span(project, trace, "bulk-pii-1")])

    assert response.status_code == 200, response.content
    _assert_redacted(_stored("bulk-pii-1"))


def test_redaction_of_another_project_with_the_same_name_applies(
    auth_client, organization, workspace, project, trace
):
    """The decision is by project name: an observe project of the same name in
    the workspace has redaction on, so the experiment project's spans are
    redacted although its own flag is off."""
    _redaction(project, False)
    Project.no_workspace_objects.create(
        name=project.name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={"pii_redaction_enabled": True},
    )

    response = _post(auth_client, [_span(project, trace, "bulk-pii-name")])

    assert response.status_code == 200, response.content
    _assert_redacted(_stored("bulk-pii-name"))


def test_redaction_off_stores_the_spans_as_sent(auth_client, project, trace):
    _redaction(project, False)
    sent = {**_span(project, trace, "bulk-pii-off"), **_content_fields()}

    response = _post(auth_client, [dict(sent)])

    assert response.status_code == 200, response.content
    span = _stored("bulk-pii-off")
    for field in (
        "input",
        "output",
        "metadata",
        "span_attributes",
        "resource_attributes",
        "span_events",
        *_content_fields(),
    ):
        assert getattr(span, field) == sent[field], field


def _otel_failure_response(auth_client, project, trace):
    """What ``create_otel_span`` returns when its scrub fails."""
    with mock.patch(
        "tracer.views.observation_span.scrub_pii_in_otel_spans",
        side_effect=PIIScrubError("PII redaction failed (RuntimeError)."),
    ):
        return auth_client.post(
            OTEL_URL,
            [{"project_name": project.name, "trace_id": str(trace.id)}],
            format="json",
        )


@pytest.mark.parametrize("failure", ["engines_unavailable", "value_fails"])
def test_scrub_failure_stores_nothing_and_answers_like_create_otel_span(
    monkeypatch, auth_client, project, trace, failure
):
    _redaction(project, True)
    expected = _otel_failure_response(auth_client, project, trace)
    if failure == "engines_unavailable":
        monkeypatch.setattr(pii_scrubber, "_ensure_engines", lambda: False)
    spans = [
        _span(project, trace, "bulk-pii-ok"),
        _span(project, trace, "bulk-pii-bad", extra=f" {FAIL_MARKER}"),
    ]

    with capture_logs() as logs:
        response = _post(auth_client, spans)

    assert response.status_code == expected.status_code == 500
    assert response.json() == expected.json()
    assert not ObservationSpan.no_workspace_objects.filter(
        id__in=["bulk-pii-ok", "bulk-pii-bad"]
    ).exists()
    # Logged once, by class name only, and never as a traceback.
    rejected = [entry for entry in logs if entry["event"] == "pii_scrub_span_rejected"]
    assert len(rejected) == 1
    assert rejected[0]["log_level"] == "warning"
    assert rejected[0]["error_type"] == "PIIScrubError"
    assert not any(entry.get("exc_info") for entry in logs)
    assert EMAIL not in json.dumps(logs, default=str)
    assert CARD not in json.dumps(logs, default=str)


def _assert_rejected_quietly(logs: list[dict]) -> None:
    """Rejected once, logged by class name only, with no traceback and no value."""
    rejected = [entry for entry in logs if entry["event"] == "pii_scrub_span_rejected"]
    assert len(rejected) == 1
    assert rejected[0]["error_type"] == "PIIScrubError"
    assert not any(entry.get("exc_info") for entry in logs)
    assert EMAIL not in json.dumps(logs, default=str)
    assert CARD not in json.dumps(logs, default=str)


def _flag_project(metadata) -> SimpleNamespace:
    """A project read only through its flag, name, organization and workspace."""
    return SimpleNamespace(
        metadata=metadata,
        name="synthetic",
        organization_id="synthetic-org",
        workspace_id=None,
    )


def test_every_content_field_is_redacted(auth_client, project, trace):
    _redaction(project, True)
    sent = {**_span(project, trace, "bulk-pii-all"), **_content_fields()}

    response = _post(auth_client, [sent])

    assert response.status_code == 200, response.content
    span = _stored("bulk-pii-all")
    _assert_redacted(span)
    for field, expected in _redacted_content_fields().items():
        assert getattr(span, field) == expected, field
    stored = json.dumps(
        {field: getattr(span, field) for field in _content_fields()}, default=str
    )
    assert EMAIL not in stored
    assert CARD not in stored
    # The image's payload is stored as sent and never scanned.
    assert not any(IMAGE_PAYLOAD in text for text in _scanned_texts())


def test_eval_attributes_served_back_as_span_attributes_are_redacted(
    auth_client, project, trace
):
    """A span stored without span attributes serves its eval attributes in their
    place."""
    _redaction(project, True)
    sent = {**_span(project, trace, "bulk-pii-eval"), **_content_fields()}
    del sent["span_attributes"]

    response = _post(auth_client, [sent])

    assert response.status_code == 200, response.content
    assert get_span_attributes(_stored("bulk-pii-eval")) == {
        "input.value": f"card {CARD_TOKEN}",
        "llm.model_name": "gpt-4o",
    }


def test_structural_fields_are_kept_and_never_scanned(auth_client, project, trace):
    _redaction(project, True)
    sent = {**_span(project, trace, "bulk-pii-structural"), **STRUCTURAL_VALUES}

    response = _post(auth_client, [sent])

    assert response.status_code == 200, response.content
    span = _stored("bulk-pii-structural")
    assert span.project_id == project.id
    assert span.trace_id == trace.id
    scanned = _scanned_texts()
    assert "bulk-pii-structural" not in scanned
    for field, value in STRUCTURAL_VALUES.items():
        assert getattr(span, field) == value, field
        assert str(value) not in scanned, field


def test_span_events_entries_that_are_not_events_are_redacted(
    auth_client, project, trace
):
    _redaction(project, True)
    sent = _span(project, trace, "bulk-pii-events")
    sent["span_events"] = [
        f"reply to {EMAIL}",
        {"name": "note", "attributes": f"card {CARD}"},
        {"name": "gen_ai.choice", "attributes": {"note": f"reply to {EMAIL}"}},
    ]

    response = _post(auth_client, [sent])

    assert response.status_code == 200, response.content
    assert _stored("bulk-pii-events").span_events == [
        f"reply to {EMAIL_TOKEN}",
        {"name": "note", "attributes": f"card {CARD_TOKEN}"},
        {"name": "gen_ai.choice", "attributes": {"note": f"reply to {EMAIL_TOKEN}"}},
    ]


def test_a_field_without_a_classification_is_redacted():
    """Only the listed structural fields are kept; any other key is scrubbed."""
    row = {
        "project": _redacting_project(),
        "synthetic_new_field": {"note": f"Write to {EMAIL}"},
        "model": "synthetic-model-1",
    }

    create_otel_span.scrub_pii_in_span_rows([row])

    assert row["synthetic_new_field"] == {"note": f"Write to {EMAIL_TOKEN}"}
    assert row["model"] == "synthetic-model-1"


def test_every_model_field_is_classified():
    """Each stored field is named as structural or as content, never both."""
    structural = create_otel_span._SPAN_ROW_STRUCTURAL_FIELDS
    content = {
        *(name for name, _key, _kind in create_otel_span._SPAN_ROW_BATCH_FIELDS),
        *create_otel_span._SPAN_ROW_ATTRIBUTE_FIELDS,
        *create_otel_span._SPAN_ROW_CONTENT_FIELDS,
    }
    fields = ObservationSpan._meta.concrete_fields
    names = {field.name for field in fields} | {field.attname for field in fields}

    assert names <= structural | content, names - structural - content
    assert not structural & content


@pytest.mark.parametrize(
    ("field", "sent", "stored"),
    [
        ("span_attributes", f"My email is {EMAIL}", f"My email is {EMAIL_TOKEN}"),
        ("resource_attributes", [f"card {CARD}"], [f"card {CARD_TOKEN}"]),
        (
            "span_events",
            {"note": f"reply to {EMAIL}"},
            {"note": f"reply to {EMAIL_TOKEN}"},
        ),
        ("eval_attributes", [f"Write to {EMAIL}"], [f"Write to {EMAIL_TOKEN}"]),
    ],
)
def test_a_value_of_another_type_is_redacted_whole(field, sent, stored):
    """A field read by the content-key rule that holds a value of another type
    is scrubbed whole, not kept."""
    row = {"project": _redacting_project(), field: sent}

    create_otel_span.scrub_pii_in_span_rows([row])

    assert row[field] == stored


def test_an_unexpected_failure_becomes_a_scrub_error_without_the_value(monkeypatch):
    monkeypatch.setattr(
        create_otel_span,
        "scrub_pii_in_span_batch",
        mock.Mock(side_effect=ValueError(f"cannot read {EMAIL}")),
    )
    row = {"project": _redacting_project(), "input": f"Write to {EMAIL}"}

    with pytest.raises(PIIScrubError) as raised:
        create_otel_span.scrub_pii_in_span_rows([row])

    assert "ValueError" in str(raised.value)
    assert EMAIL not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__


def test_an_unexpected_failure_stores_nothing_and_logs_no_value(
    monkeypatch, auth_client, project, trace
):
    _redaction(project, True)
    monkeypatch.setattr(
        create_otel_span,
        "scrub_pii_in_span_batch",
        mock.Mock(side_effect=ValueError(f"cannot read {EMAIL}")),
    )

    with capture_logs() as logs:
        response = _post(auth_client, [_span(project, trace, "bulk-pii-unexpected")])

    assert response.status_code == 500
    assert not ObservationSpan.no_workspace_objects.filter(
        id="bulk-pii-unexpected"
    ).exists()
    _assert_rejected_quietly(logs)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("status_message", f"failed {FAIL_MARKER}"),
        ("eval_attributes", {"input.value": f"text {FAIL_MARKER}"}),
        ("span_events", [f"note {FAIL_MARKER}"]),
    ],
)
def test_a_value_that_fails_in_any_content_field_stores_nothing(
    auth_client, project, trace, field, value
):
    _redaction(project, True)
    sent = {**_span(project, trace, "bulk-pii-fails"), field: value}

    with capture_logs() as logs:
        response = _post(auth_client, [sent])

    assert response.status_code == 500
    assert not ObservationSpan.no_workspace_objects.filter(id="bulk-pii-fails").exists()
    _assert_rejected_quietly(logs)


def test_a_project_flag_that_cannot_be_read_redacts(monkeypatch):
    lookup = mock.Mock(return_value={})
    monkeypatch.setattr(create_otel_span, "get_pii_settings_for_projects", lookup)

    project = _flag_project(["pii_redaction_enabled"])

    assert create_otel_span.project_pii_redaction_enabled(project) is True
    lookup.assert_not_called()


def test_a_failed_settings_lookup_redacts_and_logs_no_value(monkeypatch):
    monkeypatch.setattr(
        create_otel_span,
        "get_pii_settings_for_projects",
        mock.Mock(side_effect=RuntimeError(f"lookup of {EMAIL}")),
    )

    with capture_logs() as logs:
        enabled = create_otel_span.project_pii_redaction_enabled(_flag_project({}))

    assert enabled is True
    failed = [e for e in logs if e["event"] == "pii_settings_lookup_failed"]
    assert len(failed) == 1
    assert failed[0]["error_type"] == "RuntimeError"
    assert EMAIL not in json.dumps(logs, default=str)
