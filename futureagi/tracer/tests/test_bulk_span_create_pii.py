"""PII redaction of spans sent to ``POST /tracer/observation-span/bulk_create/``.

Most cases post spans through the view and read back what was stored; the rest
call the row scrubber or the redaction decision directly. The scrubber runs for
real over stand-in engines that recognise only the planted email and card
number, so a test can tell a redacted value from an untouched one.
"""

import copy
import hashlib
import json
import re
import uuid
from types import SimpleNamespace
from unittest import mock

import pytest
from django.core.cache import cache
from django.db import IntegrityError, models
from django.test import override_settings
from django.utils.crypto import salted_hmac
from structlog.testing import capture_logs

from model_hub.models.ai_model import AIModel
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.serializers.observation_span import ObservationSpanSerializer
from tracer.tests.id_tokens import (
    TEST_ID_TOKEN_SECRET,
    assert_collision_logged,
    expected_id_token,
)
from tracer.utils import create_otel_span, pii_scrubber
from tracer.utils.attribute_accessor import get_span_attributes
from tracer.utils.otel import calculate_cost_from_tokens
from tracer.utils.pii_scrubber import PIIScrubError

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

BULK_URL = "/tracer/observation-span/bulk_create/"
OTEL_URL = "/tracer/observation-span/create_otel_span/"
EMAIL = "synthetic.person@example.test"
EMAIL_2 = "other.person@example.test"
CARD = "4111 1111 1111 1111"
# A planted value that, unlike the emails, can sit in a URL path segment.
PHONE = "555-0100-7788"
EMAIL_TOKEN = "<EMAIL_ADDRESS>"
CARD_TOKEN = "<CREDIT_CARD>"
PHONE_TOKEN = "<PHONE_NUMBER>"
# What the stand-in engines recognise, and the entity each value is.
PLANTED = {
    EMAIL: "EMAIL_ADDRESS",
    EMAIL_2: "EMAIL_ADDRESS",
    CARD: "CREDIT_CARD",
    PHONE: "PHONE_NUMBER",
}
# The key behind the model name's digest on the cost path, with the organization.
MODEL_HASH_PURPOSE = "tracer.custom-model-pricing.v3"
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
    with override_settings(ID_TOKEN_SECRET=TEST_ID_TOKEN_SECRET):
        yield
    pii_scrubber._analyzer = None
    pii_scrubber._anonymizer = None
    pii_scrubber._INIT_FAILED = False


@pytest.fixture(autouse=True)
def _engines(monkeypatch, _reset_engines):
    """Ready stand-in engines that recognise exactly the ``PLANTED`` values, each
    where it occurs, and replace each with its entity's token. A text holding
    ``FAIL_MARKER`` makes the analyzer raise. Installed after the reset, which it
    depends on, so the reset can never clear them."""

    def find(*, text, **_kwargs):
        if FAIL_MARKER in text:
            raise RuntimeError("analyzer failure")
        return [
            SimpleNamespace(entity_type=entity, start=m.start(), end=m.end(), score=1)
            for value, entity in PLANTED.items()
            for m in re.finditer(re.escape(value), text)
        ]

    def anonymize(*, text, **_kwargs):
        for value, entity in PLANTED.items():
            text = text.replace(value, f"<{entity}>")
        return SimpleNamespace(text=text)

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


# Typed fields and checked choice fields, with values no other field of ``_span``
# holds.
KEPT_VALUES = {
    "observation_type": "tool",
    "status": "OK",
    "eval_status": "Completed",
    "latency_ms": 120,
    "prompt_tokens": 10,
    "completion_tokens": 5,
    "total_tokens": 15,
    "response_time": 0.12,
}


def _free_text_fields() -> dict:
    """The text columns a client fills freely, each carrying ``EMAIL``."""
    return {
        "model": f"model for {EMAIL}",
        "provider": f"provider for {EMAIL}",
        "operation_name": f"operation for {EMAIL}",
        "semconv_source": f"source {EMAIL}",
        "eval_id": f"eval-{EMAIL}",
        "parent_span_id": f"parent-{EMAIL}",
    }


def _redacted_free_text_fields(project) -> dict:
    """``_free_text_fields`` as redaction stores them in *project*: the ids hold
    keyed tokens, the other fields generic ones."""
    token = _id_token(project, "EMAIL_ADDRESS", EMAIL)
    return {
        "model": f"model for {EMAIL_TOKEN}",
        "provider": f"provider for {EMAIL_TOKEN}",
        "operation_name": f"operation for {EMAIL_TOKEN}",
        "semconv_source": f"source {EMAIL_TOKEN}",
        "eval_id": f"eval-{token}",
        "parent_span_id": f"parent-{token}",
    }


def _id_token(project, entity: str, value: str) -> str:
    return expected_id_token(project, value, entity)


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


@pytest.mark.parametrize("redact", [True, False])
def test_rest_span_create_and_patch_store_project_content(
    trace_write_client, project, trace, redact
):
    _redaction(project, redact)
    url = "/tracer/observation-span/"
    sent = {
        "id": f"turn-{PHONE}",
        "project": str(project.pk),
        "trace": str(trace.pk),
        "name": f"turn for {EMAIL}",
        "observation_type": "llm",
        "input": {"contact": EMAIL},
    }
    response = trace_write_client.post(url, sent, format="json")
    assert response.status_code == 201, response.content
    value = EMAIL_TOKEN if redact else EMAIL
    stored_phone = _id_token(project, "PHONE_NUMBER", PHONE) if redact else PHONE
    span = _stored(f"turn-{stored_phone}")
    assert span.input == {"contact": value}
    assert span.name == f"turn for {value}"

    response = trace_write_client.patch(
        f"{url}{span.id}/", {"output": [EMAIL]}, format="json"
    )
    assert response.status_code == 200, response.content
    span.refresh_from_db()
    assert span.input == {"contact": value}
    assert span.output == [value]


@pytest.mark.parametrize(
    "secret,parent", [("", EMAIL), (TEST_ID_TOKEN_SECRET, EMAIL_TOKEN)]
)
def test_patch_id_refusal_returns_400_without_modifying_the_span(
    trace_write_client, project, trace, secret, parent
):
    _redaction(project, True)
    span = ObservationSpan.objects.create(
        id="patch-id-check",
        trace=trace,
        project=project,
        observation_type="llm",
        parent_span_id="previous",
        name="original",
    )
    with override_settings(ID_TOKEN_SECRET=secret), capture_logs() as logs:
        response = trace_write_client.patch(
            f"/tracer/observation-span/{span.pk}/",
            {"parent_span_id": parent, "name": "replacement"},
            format="json",
        )
    assert response.status_code == 400, response.content
    assert b"Span ids must remain distinct after redaction." in response.content
    assert parent.encode() not in response.content
    assert_collision_logged(logs, project, parent)
    span.refresh_from_db()
    assert (span.name, span.parent_span_id) == ("original", "previous")


@pytest.mark.parametrize("redact", [True, False])
@pytest.mark.parametrize("bulk", [True, False])
def test_trace_writes_store_project_content(trace_write_client, project, redact, bulk):
    _redaction(project, redact)
    url = "/tracer/trace/"
    sent = {
        "external_id": "rest-trace",
        "project": str(project.pk),
        "name": f"chat for {EMAIL}",
        "input": {"contact": EMAIL},
        "output": [EMAIL],
        "metadata": {"owner": EMAIL},
        "tags": [EMAIL],
        "error": {"detail": EMAIL},
    }
    if bulk:
        response = trace_write_client.post(
            f"{url}bulk_create/", {"traces": [sent]}, format="json"
        )
        assert response.status_code == 200, response.content
    else:
        response = trace_write_client.post(url, sent, format="json")
        assert response.status_code == 201, response.content
    row = Trace.no_workspace_objects.get(project=project, external_id="rest-trace")
    value = EMAIL_TOKEN if redact else EMAIL
    assert row.name == f"chat for {value}"
    assert row.input == {"contact": value}
    assert row.output == row.tags == [value]
    assert row.metadata == {"owner": value}
    assert row.error == {"detail": value}
    response = trace_write_client.patch(
        f"{url}{row.pk}/", {"output": {"reply": EMAIL}}, format="json"
    )
    assert response.status_code == 200, response.content
    row.refresh_from_db()
    assert row.output == {"reply": value}
    assert row.input == {"contact": value}


@pytest.mark.parametrize("kind", ["trace", "observation-span"])
@pytest.mark.parametrize("redact", [True, False])
def test_project_move_respects_destination_redaction(
    trace_write_client, project, observe_project, kind, redact
):
    _redaction(project, False)
    _redaction(observe_project, redact)
    original = Trace.objects.create(project=project, input={"contact": EMAIL})
    changes = {"project": str(observe_project.pk)}
    if kind == "trace":
        row = original
    else:
        row = ObservationSpan.objects.create(
            id="ordinary",
            project=project,
            trace=original,
            name="span",
            observation_type="llm",
            input={"contact": EMAIL},
        )
        destination = Trace.objects.create(project=observe_project)
        changes["trace"] = str(destination.pk)

    response = trace_write_client.patch(
        f"/tracer/{kind}/{row.pk}/", changes, format="json"
    )
    assert response.status_code == (400 if redact else 200), response.content
    if redact:
        assert b"cannot be moved into a redacting project" in response.content
    row.refresh_from_db()
    assert row.project_id == (project.pk if redact else observe_project.pk)
    assert row.input == {"contact": EMAIL}
    if kind == "observation-span":
        assert row.trace_id == (original.pk if redact else destination.pk)


def _update_tags(client, row, tags):
    if isinstance(row, Trace):
        return client.patch(
            f"/tracer/trace/{row.pk}/tags/", {"tags": tags}, format="json"
        )
    return client.post(
        "/tracer/observation-span/update-tags/",
        {"span_id": row.pk, "tags": tags},
        format="json",
    )


@pytest.mark.parametrize("redact", [True, False])
def test_tag_actions_apply_the_project_policy(
    trace_write_client, project, trace, observation_span, redact
):
    _redaction(project, redact)
    expected = ["chat", EMAIL_TOKEN if redact else EMAIL]
    for row in (trace, observation_span):
        response = _update_tags(trace_write_client, row, ["chat", EMAIL])
        assert response.status_code == 200, response.content
        row.refresh_from_db()
        assert response.json()["result"]["tags"] == row.tags == expected


def test_tag_actions_leave_tags_unchanged_when_scrubbing_fails(
    trace_write_client, project, trace, observation_span
):
    _redaction(project, True)
    for row, event in (
        (trace, "trace_tags_update_failed"),
        (observation_span, "span_tags_update_failed"),
    ):
        original = row.tags
        with capture_logs() as logs:
            response = _update_tags(trace_write_client, row, [FAIL_MARKER])
        assert response.status_code == 400, response.content
        row.refresh_from_db()
        assert row.tags == original
        (entry,) = [record for record in logs if record["event"] == event]
        assert entry["error_type"] == "PIIScrubError"
        assert not entry.get("exc_info")
        assert FAIL_MARKER not in json.dumps(entry, default=str)
        assert FAIL_MARKER.encode() not in response.content


@pytest.mark.parametrize("route", ["span", "trace", "bulk-trace"])
def test_rest_create_scrub_failure_stores_nothing_and_logs_only_the_class(
    trace_write_client, project, trace, route
):
    _redaction(project, True)
    body = {"project": str(project.pk), "name": "scrub check", "input": FAIL_MARKER}
    if route == "span":
        body.update(trace=str(trace.pk), observation_type="llm", id="rest-scrub-check")
        rows = ObservationSpan.no_workspace_objects.filter(id="rest-scrub-check")
        url, event = "/tracer/observation-span/", "span_create_failed"
    else:
        rows = Trace.no_workspace_objects.filter(project=project, name="scrub check")
        url, event = "/tracer/trace/", "trace_write_failed"
        if route == "bulk-trace":
            url, event = f"{url}bulk_create/", "bulk_trace_create_failed"
            body = {"traces": [{**body, "input": "ordinary"}, body]}
    with capture_logs() as logs:
        response = trace_write_client.post(url, body, format="json")
    assert response.status_code == (500 if route == "trace" else 400)
    assert not rows.exists()
    (entry,) = [record for record in logs if record["event"] == event]
    assert entry["error_type"] == "PIIScrubError"
    assert not entry.get("exc_info")
    assert FAIL_MARKER not in json.dumps(entry, default=str)
    assert FAIL_MARKER.encode() not in response.content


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


def test_bulk_rows_apply_each_project_redaction_setting(
    auth_client, project, trace, organization, workspace
):
    other_project = Project.objects.create(
        name="Test Project Secondary",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="experiment",
        metadata={"key": "value"},
    )
    _redaction(project, True)
    _redaction(other_project, False)
    other_trace = Trace.objects.create(project=other_project, name="other-trace")
    redacted = _span(project, trace, "bulk-mixed-redacted")
    kept = _span(other_project, other_trace, "bulk-mixed-kept")
    sent_kept = copy.deepcopy(kept)

    response = _post(auth_client, [redacted, kept])

    assert response.status_code == 200, response.content
    _assert_redacted(_stored("bulk-mixed-redacted"))
    stored = _stored("bulk-mixed-kept")
    assert stored.input == sent_kept["input"]
    assert stored.output == sent_kept["output"]
    assert stored.metadata == sent_kept["metadata"]
    assert EMAIL in _stored_text(stored)
    assert CARD in _stored_text(stored)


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


def test_typed_and_checked_fields_are_kept_and_never_scanned(
    auth_client, project, trace
):
    _redaction(project, True)
    sent = {**_span(project, trace, "bulk-pii-kept"), **KEPT_VALUES}

    response = _post(auth_client, [sent])

    assert response.status_code == 200, response.content
    span = _stored("bulk-pii-kept")
    assert span.project_id == project.id
    assert span.trace_id == trace.id
    scanned = _scanned_texts()
    for field, value in KEPT_VALUES.items():
        assert getattr(span, field) == value, field
        assert str(value) not in scanned, field


def test_free_text_columns_are_redacted(auth_client, project, trace):
    """Model, provider, operation and convention names and the eval and parent
    ids are text a client fills freely, so they are scrubbed like content."""
    _redaction(project, True)
    sent = {**_span(project, trace, "bulk-pii-free"), **_free_text_fields()}

    response = _post(auth_client, [sent])

    assert response.status_code == 200, response.content
    span = _stored("bulk-pii-free")
    for field, expected in _redacted_free_text_fields(project).items():
        assert getattr(span, field) == expected, field


def test_an_id_holding_pii_is_stored_redacted_and_the_parent_link_holds(
    auth_client, project, trace
):
    """Ids are free-form text, so they are scrubbed: the stored id holds a keyed
    token, and a child names its parent by the same redacted id."""
    _redaction(project, True)
    parent = _span(project, trace, f"span-{EMAIL}")
    child = {**_span(project, trace, "bulk-pii-child"), "parent_span_id": parent["id"]}

    response = _post(auth_client, [parent, child])

    assert response.status_code == 200, response.content
    redacted_id = f"span-{_id_token(project, 'EMAIL_ADDRESS', EMAIL)}"
    assert re.fullmatch(r"span-<EMAIL_ADDRESS:[0-9a-f]{12}>", redacted_id)
    assert redacted_id in json.dumps(response.json())
    assert EMAIL not in json.dumps(response.json())
    assert _stored(redacted_id).parent_span_id is None
    assert _stored("bulk-pii-child").parent_span_id == redacted_id


@pytest.mark.parametrize(
    "span_id",
    [
        "span_0123456789abcdef",
        "3f2504e0-4f89-41d3-9a0c-0305e82c3301",
        "api_journey_bulk_span_k3x9",
        # Decimal digits only: OTel's shape, but it could be a card number.
        "1234567890123456",
        "12345678901234567890123456789012",
    ],
)
def test_ordinary_ids_are_scanned_and_stored_as_sent(
    auth_client, project, trace, span_id
):
    """Each id is scanned; one with nothing found is stored exactly as sent. The
    control below shows the same path does replace a value it finds."""
    _redaction(project, True)

    response = _post(auth_client, [_span(project, trace, span_id)])

    assert response.status_code == 200, response.content
    assert span_id in _scanned_texts()
    assert _stored(span_id).id == span_id


@pytest.mark.parametrize(
    "span_id", ["00f067aa0ba902b7", "4bf92f3577b34da6a3ce929d0e0e4736"]
)
def test_ids_written_as_otel_writes_them_are_kept_without_a_scan(
    auth_client, project, trace, span_id
):
    """16 or 32 hex digits with a letter among them: kept as the OTLP paths keep
    them, so a tree sent partly here and partly there stays linked."""
    _redaction(project, True)
    parent_id = "a3ce929d0e0e4736"
    sent = {**_span(project, trace, span_id), "parent_span_id": parent_id}

    response = _post(auth_client, [sent])

    assert response.status_code == 200, response.content
    assert _stored(span_id).parent_span_id == parent_id
    scanned = _scanned_texts()
    assert span_id not in scanned
    assert parent_id not in scanned


def test_an_id_with_a_found_value_is_not_stored_as_sent(auth_client, project, trace):
    _redaction(project, True)
    span_id = f"span_{PHONE}"

    response = _post(auth_client, [_span(project, trace, span_id)])

    assert response.status_code == 200, response.content
    stored_id = f"span_{_id_token(project, 'PHONE_NUMBER', PHONE)}"
    assert _stored(stored_id).id == stored_id
    assert not ObservationSpan.all_objects.filter(id=span_id).exists()


# A span id of decimal digits only, which the stand-in engines read as a card
# number in the test below, a trace id of decimal digits holding it twice, and a
# span id written as OTel writes ids, with a letter.
DECIMAL_SPAN_ID = "4111111111111111"
DECIMAL_TRACE_ID = DECIMAL_SPAN_ID * 2
HEX_SPAN_ID = "00f067aa0ba902b7"


@pytest.mark.parametrize("redaction", [True, False])
def test_a_link_names_a_span_of_decimal_digits_by_the_id_it_is_stored_under(
    auth_client, project, trace, monkeypatch, redaction
):
    """Links sent under ``fi.otel.links``, as the OTLP paths store them: in a
    redacting project a link's span id gets the rule of the span's own id, so a
    link to a span whose id became a keyed token holds the same token and the
    digits are stored nowhere else, and an id written as OTel writes one is
    kept. A link's trace id is kept as sent, as the span's trace id is, even one
    of decimal digits holding a card number. Another project stores every id as
    sent."""
    monkeypatch.setitem(PLANTED, DECIMAL_SPAN_ID, "CREDIT_CARD")
    _redaction(project, redaction)
    attributes = {
        "fi.otel.links": [
            {"trace_id": trace.id.hex, "span_id": DECIMAL_SPAN_ID, "attributes": {}},
            {"trace_id": uuid.uuid4().hex, "span_id": HEX_SPAN_ID, "attributes": {}},
            {"trace_id": DECIMAL_TRACE_ID, "span_id": HEX_SPAN_ID, "attributes": {}},
        ]
    }
    target = _span(project, trace, DECIMAL_SPAN_ID)
    source = {
        **_span(project, trace, "bulk-pii-link-source"),
        "span_attributes": attributes,
        "eval_attributes": copy.deepcopy(attributes),
    }

    response = _post(auth_client, [target, source])

    assert response.status_code == 200, response.content
    token = _id_token(project, "CREDIT_CARD", DECIMAL_SPAN_ID)
    target_id = token if redaction else DECIMAL_SPAN_ID
    linked = _stored(target_id)
    span = _stored("bulk-pii-link-source")
    links = span.span_attributes["fi.otel.links"]
    assert span.eval_attributes["fi.otel.links"] == links
    to_target, to_hex, in_decimal_trace = links
    assert to_target["span_id"] == target_id
    assert to_target["trace_id"] == trace.id.hex
    assert to_hex["span_id"] == HEX_SPAN_ID
    assert in_decimal_trace["span_id"] == HEX_SPAN_ID
    assert in_decimal_trace["trace_id"] == DECIMAL_TRACE_ID
    if redaction:
        stored = [linked.id, span.span_attributes, span.eval_attributes]
        # The kept trace id is the one copy of the digits.
        text = json.dumps(stored, default=str).replace(DECIMAL_TRACE_ID, "")
        assert DECIMAL_SPAN_ID not in text
        assert not ObservationSpan.all_objects.filter(id=DECIMAL_SPAN_ID).exists()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("status", "DONE"),
        ("status", {"code": "OK"}),
        ("observation_type", f"call for {EMAIL}"),
        ("eval_status", "finished"),
    ],
)
def test_a_choice_field_outside_its_choices_is_refused(
    auth_client, project, trace, field, value
):
    _redaction(project, True)
    sent = {**_span(project, trace, "bulk-pii-choice"), field: value}

    with capture_logs() as logs:
        response = _post(auth_client, [sent])

    assert response.status_code == 400
    body = json.dumps(response.json())
    assert field in body
    assert EMAIL not in body
    assert not ObservationSpan.no_workspace_objects.filter(
        id="bulk-pii-choice"
    ).exists()
    rejected = [e for e in logs if e["event"] == "span_field_value_rejected"]
    assert len(rejected) == 1
    assert not any(entry.get("exc_info") for entry in logs)
    assert EMAIL not in json.dumps(logs, default=str)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("status", "ERROR"),
        ("status", ""),
        ("eval_status", "NotStarted"),
        ("observation_type", "conversation"),
    ],
)
def test_a_choice_field_within_its_choices_is_kept(
    auth_client, project, trace, field, value
):
    _redaction(project, True)
    sent = {**_span(project, trace, "bulk-pii-choice-ok"), field: value}

    response = _post(auth_client, [sent])

    assert response.status_code == 200, response.content
    assert getattr(_stored("bulk-pii-choice-ok"), field) == value


def test_a_name_that_scrubbing_lengthens_is_cut_to_its_column(
    auth_client, project, trace
):
    """A token can be longer than the value it replaces; the stored text is cut to
    the column's length instead of refusing the request."""
    _redaction(project, True)
    long_token = EMAIL_TOKEN * 10

    def anonymize(*, text, **_kwargs):
        return SimpleNamespace(text=text.replace(EMAIL, long_token))

    pii_scrubber._anonymizer.anonymize.side_effect = anonymize
    sent = {
        **_span(project, trace, "bulk-pii-long"),
        "name": EMAIL * 60,
        "operation_name": EMAIL * 3,
    }

    response = _post(auth_client, [sent])

    assert response.status_code == 200, response.content
    span = _stored("bulk-pii-long")
    assert span.name == (long_token * 60)[:2000]
    assert span.operation_name == (long_token * 3)[:100]


def test_every_value_of_an_event_is_redacted_and_its_keys_kept(
    auth_client, project, trace
):
    _redaction(project, True)
    sent = _span(project, trace, "bulk-pii-event-values")
    sent["span_events"] = [
        {
            "name": f"reply to {EMAIL}",
            "timestamp": "2026-01-01T00:00:00Z",
            "note": f"card {CARD}",
            "attributes": {"plain.key": f"write to {EMAIL}"},
        }
    ]

    response = _post(auth_client, [sent])

    assert response.status_code == 200, response.content
    assert _stored("bulk-pii-event-values").span_events == [
        {
            "name": f"reply to {EMAIL_TOKEN}",
            "timestamp": "2026-01-01T00:00:00Z",
            "note": f"card {CARD_TOKEN}",
            "attributes": {"plain.key": f"write to {EMAIL_TOKEN}"},
        }
    ]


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
        "latency_ms": 120,
    }

    create_otel_span.scrub_pii_in_span_rows([row])

    assert row["synthetic_new_field"] == {"note": f"Write to {EMAIL_TOKEN}"}
    assert row["latency_ms"] == 120


def test_every_model_field_is_classified():
    """Each stored field is named once: as structural, as a checked choice field
    or as content."""
    structural = create_otel_span._SPAN_ROW_STRUCTURAL_FIELDS
    checked = set(create_otel_span._SPAN_ROW_CHOICE_FIELDS)
    content = {
        *(name for name, _key, _kind in create_otel_span._SPAN_ROW_BATCH_FIELDS),
        *create_otel_span._SPAN_ROW_ATTRIBUTE_FIELDS,
        *create_otel_span._SPAN_ROW_ID_FIELDS,
        *create_otel_span._SPAN_ROW_CONTENT_FIELDS,
    }
    fields = ObservationSpan._meta.concrete_fields
    names = {field.name for field in fields} | {field.attname for field in fields}
    classified = structural | checked | content

    assert names <= classified, names - classified
    assert not structural & content
    assert not checked & (structural | content)


def test_no_kept_field_is_a_free_text_column():
    """A field kept as sent is typed (a uuid reference, a number, a timestamp or a
    flag); the only kept text columns are the choice fields, which are checked."""
    for name in create_otel_span._SPAN_ROW_STRUCTURAL_FIELDS:
        field = ObservationSpan._meta.get_field(name)
        column = field.target_field if field.is_relation else field
        assert not isinstance(column, (models.CharField, models.TextField)), name
    for name in create_otel_span._SPAN_ROW_CHOICE_FIELDS:
        assert ObservationSpan._meta.get_field(name).choices, name


def test_a_choice_field_is_checked_before_anything_is_scrubbed(monkeypatch):
    batch = mock.Mock()
    monkeypatch.setattr(create_otel_span, "scrub_pii_in_span_batch", batch)
    row = {"project": _redacting_project(), "status": f"done for {EMAIL}"}

    with pytest.raises(create_otel_span.SpanFieldValueError) as raised:
        create_otel_span.scrub_pii_in_span_rows([row])

    assert "status" in str(raised.value)
    assert EMAIL not in str(raised.value)
    batch.assert_not_called()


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


# --- Keyed id tokens, id collisions and the cost path -------------------------


def _stored_id(project_pk: str, span_id: str) -> str:
    """The id a redacting project with this key would store for *span_id*."""
    row = {
        "project": SimpleNamespace(
            pk=project_pk, metadata={"pii_redaction_enabled": True}
        ),
        "id": span_id,
    }
    create_otel_span.scrub_pii_in_span_rows([row])
    return row["id"]


def test_id_tokens_differ_by_value_and_project_and_repeat_for_the_same_value():
    first = _stored_id("project-a", f"span-{EMAIL}")

    assert EMAIL not in first
    assert first == _stored_id("project-a", f"span-{EMAIL}")
    assert first != _stored_id("project-a", f"span-{EMAIL_2}")
    assert first != _stored_id("project-b", f"span-{EMAIL}")


@pytest.mark.parametrize("secret", [TEST_ID_TOKEN_SECRET, ""], ids=["keyed", "plain"])
def test_stored_ids_use_only_the_id_token_secret(auth_client, project, trace, secret):
    _redaction(project, True)
    long_id = f"{EMAIL}:" + "x" * 300
    email = expected_id_token(project, EMAIL) if secret else EMAIL_TOKEN
    phone = expected_id_token(project, PHONE, "PHONE_NUMBER") if secret else PHONE_TOKEN
    parent = expected_id_token(project, long_id, "LONG_ID") if secret else "<LONG_ID>"

    for index, app_key in enumerate(("synthetic-app-a", "synthetic-app-b")):
        row = _span(project, trace, f"{index}:{PHONE}")
        row["parent_span_id"] = long_id
        row["span_attributes"].update(
            {"user.id": EMAIL, "fi.otel.links": [{"span_id": long_id}]}
        )
        with override_settings(ID_TOKEN_SECRET=secret, SECRET_KEY=app_key):
            response = _post(auth_client, [row])
        if not secret:
            assert response.status_code == 400, response.content
            rows = ObservationSpan.all_objects.filter(id=f"{index}:{phone}")
            assert not rows.exists()
            continue
        assert response.status_code == 200, response.content
        stored = _stored(f"{index}:{phone}")
        assert stored.parent_span_id == parent
        assert stored.span_attributes["fi.otel.links"] == [{"span_id": parent}]
        assert stored.span_attributes["user.id"] == email


@override_settings(ID_TOKEN_SECRET="")
def test_plain_id_refusal_keeps_other_bulk_rows(auth_client, project, trace):
    _redaction(project, True)
    rows = [_span(project, trace, span_id) for span_id in ("keep", EMAIL, EMAIL_2)]
    with capture_logs() as logs:
        response = _post(auth_client, rows)

    assert_collision_logged(logs, project, EMAIL, EMAIL_2, count=2)
    assert response.status_code == 200, response.content
    assert EMAIL.encode() not in response.content
    assert EMAIL_2.encode() not in response.content
    assert _stored("keep").trace == trace
    assert not ObservationSpan.all_objects.filter(pk=EMAIL_TOKEN).exists()


@pytest.mark.parametrize("field", ["span_attributes", "eval_attributes"])
@override_settings(ID_TOKEN_SECRET="")
def test_plain_bulk_link_refuses_only_its_source(auth_client, project, trace, field):
    _redaction(project, True)
    linked = _span(project, trace, "linked")
    linked[field] = {"fi.otel.links": [{"trace_id": trace.pk.hex, "span_id": EMAIL}]}
    with capture_logs() as logs:
        response = _post(auth_client, [linked, _span(project, trace, "keep")])
    assert response.status_code == 200, response.content
    assert_collision_logged(logs, project, EMAIL, EMAIL_TOKEN)
    assert ObservationSpan.all_objects.get(trace=trace).pk == "keep"


@pytest.mark.parametrize("secret", [TEST_ID_TOKEN_SECRET, ""], ids=["keyed", "plain"])
def test_an_unscannable_id_is_stored_as_one_token(auth_client, project, trace, secret):
    _redaction(project, True)
    raw = f"span-{EMAIL}"
    analyze = pii_scrubber._analyzer.analyze.side_effect

    def find(*, text, **kwargs):
        if text == raw:
            raise UnicodeError("undecodable")
        return analyze(text=text, **kwargs)

    pii_scrubber._analyzer.analyze.side_effect = find
    row = _span(project, trace, "ordinary")
    row["span_attributes"]["user.id"] = raw
    with override_settings(ID_TOKEN_SECRET=secret):
        response = _post(auth_client, [row])
    assert response.status_code == 200, response.content
    token = (
        expected_id_token(project, raw, "UNSCANNABLE") if secret else "<UNSCANNABLE>"
    )
    assert _stored("ordinary").span_attributes["user.id"] == token


def test_two_ids_of_a_request_that_would_be_stored_as_one_are_refused(
    auth_client, project, trace
):
    """One span is sent with the token another span's id becomes, so two
    different ids would be stored as the same one."""
    _redaction(project, True)
    token_id = f"span-{_id_token(project, 'EMAIL_ADDRESS', EMAIL)}"
    spans = [_span(project, trace, f"span-{EMAIL}"), _span(project, trace, token_id)]

    with capture_logs() as logs:
        response = _post(auth_client, spans)

    assert response.status_code == 400
    body = json.dumps(response.json())
    assert EMAIL not in body
    assert token_id not in body
    assert not ObservationSpan.all_objects.filter(id=token_id).exists()
    assert_collision_logged(logs, project, EMAIL, token_id, count=2)


def test_an_id_already_stored_is_refused_without_its_value(auth_client, project, trace):
    _redaction(project, True)
    taken = f"span-{_id_token(project, 'EMAIL_ADDRESS', EMAIL)}"
    first = _span(project, trace, f"span-{EMAIL}")
    first["name"] = "stored"
    response = _post(auth_client, [first])
    assert response.status_code == 200, response.content
    spans = [
        _span(project, trace, "bulk-pii-beside"),
        _span(project, trace, f"span-{EMAIL}"),
    ]

    with capture_logs() as logs:
        response = _post(auth_client, spans)

    assert response.status_code == 200
    body = json.dumps(response.json())
    assert EMAIL not in body
    assert taken not in body
    assert _stored("bulk-pii-beside").trace_id == trace.pk
    assert _stored(taken).name == "stored"
    assert_collision_logged(logs, project, EMAIL, taken)
    assert not any(entry.get("exc_info") for entry in logs)
    text = json.dumps(logs, default=str)
    assert EMAIL not in text
    assert taken not in text


def _integrity_error(sqlstate: str, constraint: str | None) -> IntegrityError:
    """An IntegrityError as Django raises it: wrapping the driver's error, which
    carries the error code and the constraint's name. Its message quotes a value,
    as the database's does."""

    class DriverError(Exception):
        pass

    message = f"Key (contact)=({EMAIL}) fails a constraint"
    cause = DriverError(message)
    cause.sqlstate = cause.pgcode = sqlstate
    cause.diag = SimpleNamespace(constraint_name=constraint)
    error = IntegrityError(message)
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    ("sqlstate", "constraint"),
    [
        ("23514", "tracer_observation_span_cost_check"),
        ("23502", None),
        ("23505", "tracer_observation_span_other_key"),
    ],
)
def test_other_integrity_failures_get_a_generic_answer_and_log_only_their_code(
    auth_client, project, trace, sqlstate, constraint
):
    """Only a duplicate primary key is answered as a span already stored; any
    other integrity failure gets a generic answer. The log names the error code
    and the constraint, never the database's message."""
    _redaction(project, True)
    error = _integrity_error(sqlstate, constraint)

    with (
        mock.patch.object(ObservationSpan.objects, "bulk_create", side_effect=error),
        capture_logs() as logs,
    ):
        response = _post(auth_client, [_span(project, trace, "bulk-pii-integrity")])

    assert response.status_code == 400
    body = json.dumps(response.json())
    assert "could not be stored" in body
    assert "already stored" not in body
    assert EMAIL not in body
    conflicts = [e for e in logs if e["event"] == "bulk_span_conflict_rejected"]
    assert len(conflicts) == 1
    assert conflicts[0]["error_type"] == "IntegrityError"
    assert conflicts[0]["sqlstate"] == sqlstate
    assert conflicts[0]["constraint"] == constraint
    assert not any(entry.get("exc_info") for entry in logs)
    assert EMAIL not in json.dumps(logs, default=str)


@pytest.mark.parametrize(
    ("field", "prefix"), [("parent_span_id", "parent-"), ("eval_id", "eval-")]
)
def test_a_tokenised_parent_or_eval_id_equal_to_a_literal_id_is_refused(
    auth_client, project, trace, field, prefix
):
    """One span's parent_span_id or eval_id holds a value that becomes a keyed
    token; another span is sent with exactly that tokenised text as its id. The
    collision check compares the stored values of every id field of the request,
    so the request is refused before anything is written."""
    _redaction(project, True)
    literal = f"{prefix}{_id_token(project, 'EMAIL_ADDRESS', EMAIL)}"
    spans = [
        {**_span(project, trace, "bulk-pii-cross"), field: f"{prefix}{EMAIL}"},
        _span(project, trace, literal),
    ]

    with capture_logs() as logs:
        response = _post(auth_client, spans)

    assert response.status_code == 400
    body = json.dumps(response.json())
    assert EMAIL not in body
    assert literal not in body
    written = ObservationSpan.all_objects.filter(id__in=["bulk-pii-cross", literal])
    assert not written.exists()
    assert_collision_logged(logs, project, EMAIL, literal, count=2)


def test_overlapping_values_in_an_id_become_one_token_and_nothing_of_either_remains():
    """Two found values that partly overlap are replaced as one: the token is
    signed over the text both cover, so no tail of the lower-scoring one is kept
    as sent."""
    span_id = "span-qqqq-wwww-rrrr"
    first, second = span_id.index("qqqq"), span_id.index("wwww")

    def find(*, text, **_kwargs):
        if text != span_id:
            return []
        return [
            SimpleNamespace(
                entity_type="EMAIL_ADDRESS", start=first, end=second + 4, score=0.9
            ),
            SimpleNamespace(
                entity_type="PHONE_NUMBER", start=second, end=len(text), score=0.5
            ),
        ]

    pii_scrubber._analyzer.analyze.side_effect = find

    stored = _stored_id("project-a", span_id)

    project = SimpleNamespace(pk="project-a")
    joined = span_id[first:]
    assert stored == f"span-{_id_token(project, 'EMAIL_ADDRESS', joined)}"
    for part in ("qqqq", "wwww", "rrrr"):
        assert part not in stored


def test_a_chain_of_overlapping_hits_is_one_finding_named_for_the_best_hit():
    text = "aaaa-bbbb-cccc-dddd"
    chain = [
        ("PHONE_NUMBER", 0, 9, 0.4),
        ("EMAIL_ADDRESS", 5, 14, 0.8),
        ("CREDIT_CARD", 10, 19, 0.6),
    ]

    (finding,) = pii_scrubber._without_overlaps(text, chain)

    assert (finding.entity, finding.start, finding.end) == ("EMAIL_ADDRESS", 0, 19)
    assert finding.value == text
    assert finding.replacement == EMAIL_TOKEN
    touching = [("PHONE_NUMBER", 0, 4, 0.4), ("EMAIL_ADDRESS", 4, 9, 0.8)]
    found = pii_scrubber._without_overlaps(text, touching)
    assert [(f.entity, f.start, f.end) for f in found] == [
        ("PHONE_NUMBER", 0, 4),
        ("EMAIL_ADDRESS", 4, 9),
    ]


def test_ids_that_differ_only_past_the_column_length_stay_distinct(
    auth_client, project, trace
):
    """Scrubbed, these ids are still longer than the column, and cut they would
    be one. Each becomes one keyed token over its full text as sent, and a child
    naming one of them as its parent names the same token."""
    _redaction(project, True)
    stem = f"span-{EMAIL}-" + "x" * 300
    long_1, long_2 = f"{stem}1", f"{stem}2"
    child = {**_span(project, trace, "bulk-pii-long-child"), "parent_span_id": long_1}
    spans = [_span(project, trace, long_1), _span(project, trace, long_2), child]

    response = _post(auth_client, spans)

    assert response.status_code == 200, response.content
    stored_1 = _id_token(project, "LONG_ID", long_1)
    stored_2 = _id_token(project, "LONG_ID", long_2)
    assert stored_1 != stored_2
    assert len(stored_1) <= 255
    assert _stored(stored_1).id == stored_1
    assert _stored(stored_2).id == stored_2
    assert _stored("bulk-pii-long-child").parent_span_id == stored_1
    assert EMAIL not in json.dumps(response.json())


def test_parents_and_children_sent_in_separate_requests_stay_linked(
    auth_client, project, trace
):
    """Two parents whose ids differ only in the address, then their children in
    a later request: each child names its own parent."""
    _redaction(project, True)
    parents = [
        _span(project, trace, f"span-{EMAIL}"),
        _span(project, trace, f"span-{EMAIL_2}"),
    ]
    children = [
        {**_span(project, trace, "child-1"), "parent_span_id": f"span-{EMAIL}"},
        {**_span(project, trace, "child-2"), "parent_span_id": f"span-{EMAIL_2}"},
    ]

    first = _post(auth_client, parents)
    second = _post(auth_client, children)

    assert first.status_code == 200, first.content
    assert second.status_code == 200, second.content
    parent_1 = f"span-{_id_token(project, 'EMAIL_ADDRESS', EMAIL)}"
    parent_2 = f"span-{_id_token(project, 'EMAIL_ADDRESS', EMAIL_2)}"
    assert parent_1 != parent_2
    assert _stored("child-1").parent_span_id == _stored(parent_1).id
    assert _stored("child-2").parent_span_id == _stored(parent_2).id


def test_redaction_off_keeps_ids_free_text_and_choice_values_as_sent(
    auth_client, project, trace
):
    """The id tokens, the free-text scrub and the choice check apply only to a
    project that redacts."""
    _redaction(project, False)
    kept = {
        **_free_text_fields(),
        "status": "DONE",
        "eval_status": "finished",
        "observation_type": "custom",
    }
    sent = {**_span(project, trace, f"span-{EMAIL}"), **kept}

    response = _post(auth_client, [sent])

    assert response.status_code == 200, response.content
    span = _stored(f"span-{EMAIL}")
    for field, value in kept.items():
        assert getattr(span, field) == value, field
    assert _scanned_texts() == []


def test_the_cost_path_logs_and_caches_only_a_keyed_digest_of_the_model(
    auth_client, project, trace
):
    """The digest is an HMAC keyed by the purpose label and the organization, so
    a guessed model name cannot be checked against it without the key; the
    unkeyed sha256 of the name is never logged or used as a cache key."""
    _redaction(project, True)
    # Unique, so no earlier test's cached price can skip the lookup.
    model = f"model-{uuid.uuid4().hex} for {EMAIL}"
    sent = {
        **_span(project, trace, "bulk-pii-cost"),
        "model": model,
        "prompt_tokens": 10,
    }

    with capture_logs() as logs:
        response = _post(auth_client, [sent])

    assert response.status_code == 200, response.content
    text = json.dumps(logs, default=str)
    assert model not in text
    assert EMAIL not in text
    misses = [e for e in logs if e["event"] == "custom_model_pricing_not_found"]
    assert len(misses) == 1
    organization_id = misses[0]["organization_id"]
    salt = f"{MODEL_HASH_PURPOSE}:{organization_id}"
    digest = salted_hmac(salt, model.encode(), algorithm="sha256").hexdigest()
    model_hash = digest[:16]
    assert misses[0]["model_hash"] == model_hash
    unkeyed = hashlib.sha256(model.encode()).hexdigest()[:16]
    assert unkeyed != model_hash
    assert unkeyed not in text
    # The miss is cached for the span's workspace, under the digest only.
    scope = f"{organization_id}:{project.workspace_id}"
    cached = cache.get(f"custom_model_pricing:v4:{scope}:{model_hash}")
    generation = cache.get(f"custom_model_pricing:v4:{organization_id}:pattern_gen")
    assert generation
    assert cached == {"not_found": True, "gen": generation}
    assert cache.get(f"custom_model_pricing:v3:{scope}:{model_hash}") is None
    assert cache.get(f"custom_model_pricing:v2:{scope}:{model}") is None
    assert cache.get(f"custom_model_pricing:v2:{organization_id}:{unkeyed}") is None
    assert cache.get(f"custom_model_pricing:{organization_id}:{model}") is None
    assert organization_id == str(project.organization_id)


@pytest.mark.parametrize("field", ["prompt_tokens", "completion_tokens"])
def test_a_token_count_that_is_not_a_number_is_refused_without_its_value(
    auth_client, project, trace, field
):
    """The cost estimate reads the counts before anything is scrubbed; the
    answer and the log name the field, never the value."""
    _redaction(project, True)
    sent = {**_span(project, trace, "bulk-pii-tokens"), field: f"count {EMAIL}"}

    with capture_logs() as logs:
        response = _post(auth_client, [sent])

    assert response.status_code == 400
    body = json.dumps(response.json())
    assert f"{field} must be a number" in body
    assert EMAIL not in body
    assert not ObservationSpan.no_workspace_objects.filter(
        id="bulk-pii-tokens"
    ).exists()
    rejected = [e for e in logs if e["event"] == "span_number_field_rejected"]
    assert len(rejected) == 1
    assert rejected[0]["field"] == field
    assert rejected[0]["error_type"] == "NumberFieldError"
    assert not any(entry.get("exc_info") for entry in logs)
    assert EMAIL not in json.dumps(logs, default=str)


def test_an_unexpected_failure_is_logged_by_its_class_only(auth_client, project, trace):
    """A latency that is not a number fails when the row is stored, with an
    error that quotes it; neither its text nor a traceback is logged."""
    _redaction(project, True)
    sent = {**_span(project, trace, "bulk-pii-latency"), "latency_ms": EMAIL}

    with capture_logs() as logs:
        response = _post(auth_client, [sent])

    assert response.status_code == 400
    assert EMAIL not in json.dumps(response.json())
    assert not ObservationSpan.no_workspace_objects.filter(
        id="bulk-pii-latency"
    ).exists()
    failed = [e for e in logs if e["event"] == "bulk_span_create_failed"]
    assert len(failed) == 1
    assert not any(entry.get("exc_info") for entry in logs)
    assert EMAIL not in json.dumps(logs, default=str)


def test_a_token_count_error_names_the_field_without_the_value():
    with pytest.raises(ValueError) as raised:
        calculate_cost_from_tokens(
            prompt_tokens=f"count {EMAIL}", completion_tokens=0, model="gpt-4o"
        )

    assert str(raised.value) == "prompt_tokens must be a number"
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__


# --- Adapter keys, the legacy attribute copy and malformed events -------------


@pytest.mark.parametrize(
    "key",
    [
        "langfuse.observation.input",
        "langfuse.observation.output",
        "langfuse.observation.metadata",
        "langfuse.trace.input",
        "traceloop.entity.input",
        "traceloop.entity.output",
        "traceloop.association.properties.contact",
        "Langfuse.Observation.Input",
    ],
)
def test_adapter_keys_are_redacted_as_on_the_otlp_path(
    auth_client, project, trace, key
):
    """These keys match neither the batch scrubber's exact names nor its
    substrings; the OTLP path scrubs them by prefix, and so does this one, in
    span_attributes and in its legacy copy."""
    _redaction(project, True)
    attributes = {key: f"Write to {EMAIL}", "llm.model_name": "gpt-4o"}
    sent = {
        **_span(project, trace, "bulk-pii-adapter"),
        "span_attributes": attributes,
        "eval_attributes": dict(attributes),
    }

    response = _post(auth_client, [sent])

    assert response.status_code == 200, response.content
    span = _stored("bulk-pii-adapter")
    expected = {key: f"Write to {EMAIL_TOKEN}", "llm.model_name": "gpt-4o"}
    assert span.span_attributes == expected
    assert span.eval_attributes == expected


def test_a_legacy_attribute_copy_is_never_served_raw(auth_client, project, trace):
    """Sent without span_attributes, eval_attributes is what the serializer and
    the attribute accessor serve as the span's attributes."""
    _redaction(project, True)
    sent = {
        "id": "bulk-pii-legacy",
        "project": str(project.id),
        "trace": str(trace.id),
        "name": "legacy",
        "observation_type": "llm",
        "eval_attributes": {"input.value": f"My email is {EMAIL}"},
    }

    response = _post(auth_client, [sent])

    assert response.status_code == 200, response.content
    span = _stored("bulk-pii-legacy")
    expected = {"input.value": f"My email is {EMAIL_TOKEN}"}
    assert ObservationSpanSerializer().get_span_attributes(span) == expected
    assert get_span_attributes(span) == expected


@pytest.mark.parametrize(
    ("sent", "stored"),
    [
        ([f"reply to {EMAIL}"], [f"reply to {EMAIL_TOKEN}"]),
        (
            [{"name": "x", "attributes": json.dumps({"note": CARD})}],
            [{"name": "x", "attributes": json.dumps({"note": CARD_TOKEN})}],
        ),
        (
            [{"name": "exception", "attributes": {}, "message": f"to {EMAIL}"}],
            [{"name": "exception", "attributes": {}, "message": f"to {EMAIL_TOKEN}"}],
        ),
    ],
)
def test_malformed_events_and_extra_event_keys_are_redacted(
    auth_client, project, trace, sent, stored
):
    """An event that is text, an event whose attributes are text (here JSON
    text), and a key of an event beside its attributes."""
    _redaction(project, True)
    span = {**_span(project, trace, "bulk-pii-malformed"), "span_events": sent}

    response = _post(auth_client, [span])

    assert response.status_code == 200, response.content
    assert _stored("bulk-pii-malformed").span_events == stored


# File-read evidence the bulk path takes out before redaction.
FILE_PATH = "/home/synthetic/private/notes.md"
FILE_EVIDENCE = {"fi.skill.files_read.path": FILE_PATH}


@pytest.mark.parametrize("redaction", [True, False])
@pytest.mark.parametrize("evidence", [False, True])
def test_text_attribute_fields_are_redacted_whole_without_file_evidence(
    auth_client, project, trace, redaction, evidence
):
    """Attribute and event fields sent as JSON text are scrubbed whole, as any
    text field is, so a value under a key that is not a content key is redacted
    too. File evidence is taken out first, and the field stays text."""
    _redaction(project, redaction)
    extra = FILE_EVIDENCE if evidence else {}
    attributes = {"app.note": f"to {EMAIL}", **extra}
    events = [{"name": "read", "attributes": {"app.note": f"to {EMAIL}", **extra}}]
    sent = {
        **_span(project, trace, "bulk-pii-text"),
        "span_attributes": json.dumps(attributes),
        "eval_attributes": json.dumps(attributes),
        "resource_attributes": json.dumps(attributes),
        "span_events": json.dumps(events),
    }

    response = _post(auth_client, [sent])

    assert response.status_code == 200, response.content
    span = _stored("bulk-pii-text")
    note = {"app.note": f"to {EMAIL_TOKEN if redaction else EMAIL}"}
    expected = json.dumps(note)
    assert span.span_attributes == expected
    assert span.eval_attributes == expected
    assert span.resource_attributes == expected
    assert span.span_events == json.dumps([{"name": "read", "attributes": note}])
    stored = _stored_text(span) + json.dumps(span.eval_attributes)
    assert FILE_PATH not in stored
    if redaction:
        assert EMAIL not in stored


def test_text_event_attributes_are_redacted_whole_without_file_evidence(
    auth_client, project, trace
):
    """An event whose attributes are JSON text holding file evidence keeps them
    as text without it, and is redacted as an event with text attributes is."""
    _redaction(project, True)
    attributes = json.dumps({"note": CARD, **FILE_EVIDENCE})
    sent = {
        **_span(project, trace, "bulk-pii-event-text"),
        "span_events": [{"name": "x", "attributes": attributes}],
    }

    response = _post(auth_client, [sent])

    assert response.status_code == 200, response.content
    assert _stored("bulk-pii-event-text").span_events == [
        {"name": "x", "attributes": json.dumps({"note": CARD_TOKEN})}
    ]


# JSON text cut short: it reads as no container, and it names the namespace.
CUT_SHORT_ATTRIBUTES = '{"fi.skill.files_read.path": "' + FILE_PATH
CUT_SHORT_EVENTS = '[{"name": "read", "attributes": ' + CUT_SHORT_ATTRIBUTES


@pytest.mark.parametrize("redaction", [True, False])
@pytest.mark.parametrize(
    "events,kept",
    [
        (CUT_SHORT_EVENTS, []),
        (
            [{"name": "read", "attributes": CUT_SHORT_ATTRIBUTES}],
            [{"name": "read", "attributes": {}}],
        ),
    ],
)
def test_unreadable_text_naming_file_evidence_is_stored_empty(
    auth_client, project, trace, redaction, events, kept
):
    """Text that does not read as its field's container is kept as sent unless
    it names the file-read namespace; then it is stored empty, as the readers
    read it."""
    _redaction(project, redaction)
    sent = {
        **_span(project, trace, "bulk-pii-cut-short"),
        "span_attributes": CUT_SHORT_ATTRIBUTES,
        "eval_attributes": CUT_SHORT_ATTRIBUTES,
        "resource_attributes": CUT_SHORT_ATTRIBUTES,
        "span_events": events,
    }

    response = _post(auth_client, [sent])

    assert response.status_code == 200, response.content
    span = _stored("bulk-pii-cut-short")
    assert span.span_attributes == span.eval_attributes == {}
    assert span.resource_attributes == {}
    assert span.span_events == kept


# The reserved key written with a JSON escape, so no text below holds the mark.
ESCAPED_DOTTED_KEY = '"fi.skill.files\\u005fread.path"'
ESCAPED_REPEATED = (
    '{"fi": {"skill": {"files\\u005fread": {"path": "' + FILE_PATH + '"}}}, "fi": 1}'
)
ESCAPED_CUT_SHORT = "{" + ESCAPED_DOTTED_KEY + ': "' + FILE_PATH
ESCAPED_OVER_ENCODED = json.dumps(
    json.dumps("{" + ESCAPED_DOTTED_KEY + ': "' + FILE_PATH + '"}')
)
# The mark's first letter escaped two layers down, with that escape's own "u"
# escaped by the layer above it.
ESCAPED_ESCAPE_KEY = '"fi.skill.\\\\\\u00750066iles_read.path"'
ESCAPED_ESCAPE_CUT_SHORT = "{" + ESCAPED_ESCAPE_KEY + ': "' + FILE_PATH
ESCAPED_ESCAPE_OVER_ENCODED = json.dumps(
    json.dumps("{" + ESCAPED_ESCAPE_KEY + ': "' + FILE_PATH + '"}')
)
EVENT_HEAD = '[{"name": "read", "attributes": '


@pytest.mark.parametrize(
    "attributes,events,kept_attributes,kept_events",
    [
        (
            ESCAPED_REPEATED,
            [{"name": "read", "attributes": ESCAPED_REPEATED}],
            '{"fi": 1}',
            [{"name": "read", "attributes": '{"fi": 1}'}],
        ),
        (ESCAPED_CUT_SHORT, EVENT_HEAD + ESCAPED_CUT_SHORT, {}, []),
        (
            ESCAPED_CUT_SHORT,
            [{"name": "read", "attributes": ESCAPED_CUT_SHORT}],
            {},
            [{"name": "read", "attributes": {}}],
        ),
        (
            ESCAPED_OVER_ENCODED,
            [{"name": "read", "attributes": ESCAPED_OVER_ENCODED}],
            {},
            [{"name": "read", "attributes": {}}],
        ),
        (ESCAPED_OVER_ENCODED, ESCAPED_OVER_ENCODED, {}, []),
        (ESCAPED_ESCAPE_CUT_SHORT, EVENT_HEAD + ESCAPED_ESCAPE_CUT_SHORT, {}, []),
        (
            ESCAPED_ESCAPE_OVER_ENCODED,
            [{"name": "read", "attributes": ESCAPED_ESCAPE_OVER_ENCODED}],
            {},
            [{"name": "read", "attributes": {}}],
        ),
    ],
)
def test_an_escaped_file_evidence_key_is_not_stored_when_not_redacting(
    auth_client, project, trace, attributes, events, kept_attributes, kept_events
):
    """A reserved key written with a JSON escape is found as the plain key is:
    repeated-key copies are written out, and text that does not read as its
    container is stored empty. The project keeps everything else as sent."""
    _redaction(project, False)
    sent = {
        **_span(project, trace, "bulk-pii-escaped"),
        "span_attributes": attributes,
        "span_events": events,
    }

    response = _post(auth_client, [sent])

    assert response.status_code == 200, response.content
    span = _stored("bulk-pii-escaped")
    assert span.span_attributes == kept_attributes
    assert span.span_events == kept_events
    assert FILE_PATH not in _stored_text(span)


def test_a_doubly_escaped_file_evidence_key_is_not_stored_when_redacting(
    auth_client, project, trace
):
    """Text that does not read as its container is checked before the scrub,
    so a project that redacts stores it empty as one that does not."""
    _redaction(project, True)
    sent = {
        **_span(project, trace, "bulk-pii-escaped-escape"),
        "span_attributes": ESCAPED_ESCAPE_CUT_SHORT,
        "span_events": EVENT_HEAD + ESCAPED_ESCAPE_CUT_SHORT,
    }

    response = _post(auth_client, [sent])

    assert response.status_code == 200, response.content
    span = _stored("bulk-pii-escaped-escape")
    assert span.span_attributes == {}
    assert span.span_events == []
    assert FILE_PATH not in _stored_text(span)


# A ``fi`` container held as text that repeats a key: the first copy holds the
# evidence, and the last value, which is what the text reads as, hides it.
HIDDEN_FI_TEXT = (
    '{"skill": {"files_read": {"path": "' + FILE_PATH + '"}}, "skill": {"n": 1}}'
)


@pytest.mark.parametrize("redaction", [True, False])
def test_bulk_container_text_repeating_a_key_is_written_again(
    auth_client, project, trace, redaction
):
    """A ``fi`` value held as text that repeats a key is stored as what it
    reads as, in attributes and in events, so the hidden copy is not kept."""
    _redaction(project, redaction)
    sent = {
        **_span(project, trace, "bulk-pii-hidden-fi"),
        "span_attributes": {"fi": HIDDEN_FI_TEXT, "llm.model_name": "gpt-4o"},
        "span_events": [{"name": "read", "attributes": {"fi": HIDDEN_FI_TEXT}}],
    }

    response = _post(auth_client, [sent])

    assert response.status_code == 200, response.content
    span = _stored("bulk-pii-hidden-fi")
    assert FILE_PATH not in _stored_text(span)
    assert json.loads(span.span_attributes["fi"]) == {"skill": {"n": 1}}
    assert span.span_attributes["llm.model_name"] == "gpt-4o"
    event_fi = span.span_events[0]["attributes"]["fi"]
    assert json.loads(event_fi) == {"skill": {"n": 1}}


@pytest.mark.parametrize("redaction", [True, False])
def test_bulk_container_text_that_does_not_read_as_an_object_is_dropped(
    auth_client, project, trace, redaction
):
    """A ``fi`` value held as text cut short cannot be shown free of the
    evidence it holds, so the key is dropped and the rest is kept."""
    _redaction(project, redaction)
    cut = HIDDEN_FI_TEXT[: HIDDEN_FI_TEXT.index(FILE_PATH) + len(FILE_PATH)]
    sent = {
        **_span(project, trace, "bulk-pii-cut-fi"),
        "span_attributes": {"fi": cut, "llm.model_name": "gpt-4o"},
    }

    response = _post(auth_client, [sent])

    assert response.status_code == 200, response.content
    span = _stored("bulk-pii-cut-fi")
    assert FILE_PATH not in _stored_text(span)
    assert "fi" not in span.span_attributes
    assert span.span_attributes["llm.model_name"] == "gpt-4o"


def test_rest_container_text_repeating_a_key_is_written_again(
    trace_write_client, project, trace
):
    """The single-span create writes a repeating ``fi`` text again as bulk
    does, on a project that keeps everything else as sent."""
    _redaction(project, False)
    sent = {
        "id": "rest-hidden-fi",
        "project": str(project.pk),
        "trace": str(trace.pk),
        "name": "read",
        "observation_type": "tool",
        "span_events": [{"name": "read", "attributes": {"fi": HIDDEN_FI_TEXT}}],
    }

    response = trace_write_client.post("/tracer/observation-span/", sent, format="json")

    assert response.status_code == 201, response.content
    span = _stored("rest-hidden-fi")
    assert FILE_PATH not in _stored_text(span)
    event_fi = span.span_events[0]["attributes"]["fi"]
    assert json.loads(event_fi) == {"skill": {"n": 1}}


def test_a_text_eval_attributes_in_span_attributes_is_cleaned_then_redacted(
    auth_client, project, trace
):
    """File evidence goes from text held in a dict's eval_attributes, and a
    value under a content key inside that text is redacted."""
    _redaction(project, True)
    inner = json.dumps({"input.value": f"to {EMAIL}", **FILE_EVIDENCE})
    sent = {
        **_span(project, trace, "bulk-pii-eval-text"),
        "span_attributes": {"llm.model_name": "gpt-4o", "eval_attributes": inner},
    }

    response = _post(auth_client, [sent])

    assert response.status_code == 200, response.content
    span = _stored("bulk-pii-eval-text")
    stored = _stored_text(span)
    assert FILE_PATH not in stored
    assert EMAIL not in stored
    assert span.span_attributes["llm.model_name"] == "gpt-4o"
    assert json.loads(span.span_attributes["eval_attributes"]) == {
        "input.value": f"to {EMAIL_TOKEN}"
    }


def _keyed_events(value, extra):
    """One event with *value* as a key of the event and of its attributes."""
    return [{"name": "read", value: "key", "attributes": {value: "key", **extra}}]


@pytest.mark.parametrize("redaction", [True, False])
@pytest.mark.parametrize("evidence", [False, True])
def test_rest_span_text_events_are_redacted_whole(
    trace_write_client, project, trace, redaction, evidence
):
    """Create and update keep events sent as JSON text as text, without any
    file evidence, so redaction scrubs them whole: keys as well as values."""
    _redaction(project, redaction)
    extra = FILE_EVIDENCE if evidence else {}
    url = "/tracer/observation-span/"
    sent = {
        "id": "rest-text-events",
        "project": str(project.pk),
        "trace": str(trace.pk),
        "name": "read",
        "observation_type": "tool",
        "span_events": json.dumps(_keyed_events(EMAIL, extra)),
    }

    response = trace_write_client.post(url, sent, format="json")

    assert response.status_code == 201, response.content
    span = _stored("rest-text-events")
    value = EMAIL_TOKEN if redaction else EMAIL
    assert span.span_events == json.dumps(_keyed_events(value, {}))

    changes = {"span_events": json.dumps(_keyed_events(EMAIL_2, extra))}
    response = trace_write_client.patch(f"{url}{span.pk}/", changes, format="json")

    assert response.status_code == 200, response.content
    span.refresh_from_db()
    value = EMAIL_TOKEN if redaction else EMAIL_2
    assert span.span_events == json.dumps(_keyed_events(value, {}))


@pytest.mark.parametrize("redaction", [True, False])
def test_rest_span_unreadable_events_naming_file_evidence_are_stored_empty(
    trace_write_client, project, trace, redaction
):
    _redaction(project, redaction)
    url = "/tracer/observation-span/"
    sent = {
        "id": "rest-cut-short-events",
        "project": str(project.pk),
        "trace": str(trace.pk),
        "name": "read",
        "observation_type": "tool",
        "span_events": CUT_SHORT_EVENTS,
    }

    response = trace_write_client.post(url, sent, format="json")

    assert response.status_code == 201, response.content
    assert _stored("rest-cut-short-events").span_events == []


@pytest.mark.parametrize(
    "events,kept",
    [
        (
            [{"name": "read", "attributes": ESCAPED_REPEATED}],
            [{"name": "read", "attributes": '{"fi": 1}'}],
        ),
        (EVENT_HEAD + ESCAPED_CUT_SHORT, []),
        (
            [{"name": "read", "attributes": ESCAPED_CUT_SHORT}],
            [{"name": "read", "attributes": {}}],
        ),
        (
            [{"name": "read", "attributes": ESCAPED_OVER_ENCODED}],
            [{"name": "read", "attributes": {}}],
        ),
        (ESCAPED_OVER_ENCODED, []),
        (EVENT_HEAD + ESCAPED_ESCAPE_CUT_SHORT, []),
        (
            [{"name": "read", "attributes": ESCAPED_ESCAPE_CUT_SHORT}],
            [{"name": "read", "attributes": {}}],
        ),
        (ESCAPED_ESCAPE_OVER_ENCODED, []),
    ],
)
def test_rest_span_events_with_an_escaped_file_evidence_key_are_not_stored(
    trace_write_client, project, trace, events, kept
):
    """The single-span create checks events as bulk does: a reserved key written
    with a JSON escape is found in repeated-key, cut-short and over-encoded
    text, on a project that keeps everything else as sent."""
    _redaction(project, False)
    sent = {
        "id": "rest-escaped-events",
        "project": str(project.pk),
        "trace": str(trace.pk),
        "name": "read",
        "observation_type": "tool",
        "span_events": events,
    }

    response = trace_write_client.post("/tracer/observation-span/", sent, format="json")

    assert response.status_code == 201, response.content
    span = _stored("rest-escaped-events")
    assert span.span_events == kept
    assert FILE_PATH not in _stored_text(span)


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


@pytest.mark.parametrize("redaction", [True, False])
@pytest.mark.parametrize("encoded", [False, True])
@pytest.mark.parametrize("depth,whole", NESTED_DEPTHS)
def test_a_nested_content_key_is_redacted_only_when_redacting(
    auth_client, project, trace, redaction, encoded, depth, whole
):
    """In span_attributes and in its legacy copy, eval_attributes. Within the
    bound only the content key's value is scrubbed; past it, every value. JSON
    text of an object is walked the same way and stored as text."""
    _redaction(project, redaction)
    value = f"Write to {EMAIL}"
    nested = _nested(depth, value, value)
    attribute = json.dumps(nested) if encoded else nested
    sent = {
        **_span(project, trace, "bulk-pii-nested"),
        "span_attributes": {"app.payload": attribute},
        "eval_attributes": {"app.payload": attribute},
    }

    response = _post(auth_client, [sent])

    assert response.status_code == 200, response.content
    span = _stored("bulk-pii-nested")
    token = f"Write to {EMAIL_TOKEN}"
    redacted = _nested(depth, token, token if whole else value)
    stored = redacted if redaction else nested
    expected = {"app.payload": json.dumps(stored) if encoded else stored}
    assert span.span_attributes == expected
    assert span.eval_attributes == expected


@pytest.mark.parametrize("redaction", [True, False])
def test_metadata_and_end_user_attributes_are_redacted_only_when_redacting(
    auth_client, project, trace, redaction
):
    """As the OTLP paths store them: the metadata attributes whole, and the end
    user's id with the keyed token those paths give it."""
    _redaction(project, redaction)
    attributes = {
        "metadata": {"contact": EMAIL},
        "user.metadata": json.dumps({"contact": EMAIL}),
        "user.id": f"user-{EMAIL}",
        "llm.model_name": "gpt-4o",
    }
    sent = {
        **_span(project, trace, "bulk-pii-user"),
        "span_attributes": attributes,
        "eval_attributes": dict(attributes),
    }

    response = _post(auth_client, [sent])

    assert response.status_code == 200, response.content
    span = _stored("bulk-pii-user")
    if redaction:
        expected = {
            "metadata": {"contact": EMAIL_TOKEN},
            "user.metadata": json.dumps({"contact": EMAIL_TOKEN}),
            "user.id": f"user-{_id_token(project, 'EMAIL_ADDRESS', EMAIL)}",
            "llm.model_name": "gpt-4o",
        }
    else:
        expected = attributes
    assert span.span_attributes == expected
    assert span.eval_attributes == expected


@pytest.mark.parametrize(
    "secret,user_id,kept",
    [
        ("", EMAIL, False),
        ("", EMAIL_2, False),
        (TEST_ID_TOKEN_SECRET, EMAIL, True),
        ("", "customer-42", True),
    ],
    ids=["plain-changed", "plain-changed-other", "keyed-changed", "plain-unchanged"],
)
def test_a_bulk_span_keeps_its_end_user_unless_a_plain_token_replaced_its_id(
    auth_client, project, trace, end_user, secret, user_id, kept
):
    """Without a key, distinct users' ids become the same plain token, so a span
    whose end user id redaction changed is stored unlinked from the end user it
    names. With a key, or for an id redaction left as sent, the link is kept."""
    _redaction(project, True)
    row = _span(project, trace, "bulk-end-user")
    row["span_attributes"]["user.id"] = user_id
    row["end_user_id"] = str(end_user.pk)

    with override_settings(ID_TOKEN_SECRET=secret), capture_logs() as logs:
        response = _post(auth_client, [row])

    assert response.status_code == 200, response.content
    stored = _stored("bulk-end-user")
    drops = [entry for entry in logs if entry["event"] == "span_end_user_dropped"]
    if kept:
        assert stored.end_user_id == end_user.pk
        assert drops == []
        return
    assert stored.end_user_id is None
    assert stored.span_attributes["user.id"] == EMAIL_TOKEN
    assert drops == [
        {
            "event": "span_end_user_dropped",
            "log_level": "warning",
            "project_id": str(project.pk),
            "reason": "end_user_id_redacted",
        }
    ]


# Each column the OTLP paths fill from an attribute, that attribute, and the
# value sent in both.
COLUMN_SOURCES = [
    ("model", "llm.model_name", f"model for {EMAIL}"),
    ("provider", "llm.system", f"vendor for {EMAIL}"),
    ("operation_name", "gen_ai.operation.name", f"chat for {EMAIL}"),
    ("model_parameters", "gen_ai.request.parameters", {"user": EMAIL}),
    ("tags", "tag.tags", ["chat", f"owner {EMAIL}"]),
]


@pytest.mark.parametrize("redaction", [True, False])
def test_each_column_and_the_attribute_it_is_read_from_agree(
    auth_client, project, trace, redaction
):
    """Sent with the same value in the column, span_attributes and its legacy
    copy, a redacting project stores the same token in all three; another
    project stores the value in all three."""
    _redaction(project, redaction)
    attributes = {key: sent for _column, key, sent in COLUMN_SOURCES}
    sent_span = {
        **_span(project, trace, "bulk-pii-columns"),
        **{column: sent for column, _key, sent in COLUMN_SOURCES},
        "span_attributes": attributes,
        "eval_attributes": dict(attributes),
    }

    response = _post(auth_client, [sent_span])

    assert response.status_code == 200, response.content
    span = _stored("bulk-pii-columns")
    for column, key, sent in COLUMN_SOURCES:
        stored = getattr(span, column)
        assert span.span_attributes[key] == stored, column
        assert span.eval_attributes[key] == stored, column
        if redaction:
            assert EMAIL not in json.dumps(stored), column
        else:
            assert stored == sent, column


@pytest.mark.parametrize(
    "case_id,links_value",
    [
        (
            "json-list",
            lambda trace_hex: json.dumps(
                [
                    {"trace_id": trace_hex, "span_id": EMAIL},
                    {"trace_id": trace_hex, "span_id": "0123456789abcdef"},
                ]
            ),
        ),
        (
            "json-dict",
            lambda trace_hex: json.dumps({"trace_id": trace_hex, "span_id": EMAIL}),
        ),
        (
            "bare-dict",
            lambda trace_hex: {"trace_id": trace_hex, "span_id": EMAIL},
        ),
        (
            "opaque-string",
            lambda _trace_hex: f"link-{EMAIL}",
        ),
        (
            "malformed-json-string",
            lambda _trace_hex: f'[{{"span_id": "{EMAIL}"',
        ),
        (
            "list-with-non-dict-entries",
            lambda trace_hex: [
                EMAIL,
                json.dumps({"trace_id": trace_hex, "span_id": EMAIL}),
            ],
        ),
    ],
)
def test_bulk_non_list_and_non_dict_link_attributes_are_scrubbed(
    auth_client, project, trace, case_id, links_value
):
    """Bulk span create scrubs fi.otel.links even when sent as JSON text, a
    bare dict, an opaque string, or a list containing non-dict entries."""
    _redaction(project, True)
    raw_links = links_value(trace.pk.hex)
    sent_span = {
        **_span(project, trace, f"bulk-links-{case_id}"),
        "span_attributes": {"fi.otel.links": raw_links},
        "eval_attributes": {"fi.otel.links": raw_links},
    }

    response = _post(auth_client, [sent_span])

    assert response.status_code == 200, response.content
    stored = _stored(f"bulk-links-{case_id}")
    expected_token = _id_token(project, "EMAIL_ADDRESS", EMAIL)
    for attr_field in ("span_attributes", "eval_attributes"):
        stored_links = getattr(stored, attr_field)["fi.otel.links"]
        assert EMAIL not in json.dumps(stored_links), (case_id, attr_field)
        assert expected_token in json.dumps(stored_links), (case_id, attr_field)
        if case_id == "json-list":
            parsed = json.loads(stored_links)
            assert parsed == [
                {"trace_id": trace.pk.hex, "span_id": expected_token},
                {"trace_id": trace.pk.hex, "span_id": "0123456789abcdef"},
            ]
