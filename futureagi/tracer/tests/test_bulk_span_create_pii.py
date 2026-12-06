"""PII redaction of spans sent to ``POST /tracer/observation-span/bulk_create/``.

Each case posts spans through the view and reads back what was stored. The
scrubber runs for real over stand-in engines that recognise only the planted
email and card number, so a test can tell a redacted value from an untouched one.
"""

import json
from types import SimpleNamespace
from unittest import mock

import pytest
from structlog.testing import capture_logs

from model_hub.models.ai_model import AIModel
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.utils import pii_scrubber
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
    sent = _span(project, trace, "bulk-pii-off")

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
