"""PII redaction of traces sent to the Langfuse-compatible ingestion endpoint.

Each case posts a batch through the view and reads back what was stored. The
scrubber runs for real over stand-in engines that recognise only the planted
email, so a test can tell a redacted value from an untouched one.
"""

import base64
import json
import re
import uuid
from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from unittest import mock

import pytest
from django.core.management import CommandError, call_command
from django.db import OperationalError, models
from django.test import override_settings
from django.utils import timezone
from structlog.testing import capture_logs

from accounts.models.user import OrgApiKey
from model_hub.models.ai_model import AIModel
from model_hub.models.annotation_queues import AnnotationQueue, QueueItem
from model_hub.models.choices import AnnotationTypeChoices
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.curated_writer import (
    CuratedEndUser,
    CuratedSession,
)
from tracer.services.clickhouse.v2.deterministic_id import (
    deterministic_end_user_id,
    deterministic_trace_session_id,
)
from tracer.tests.id_tokens import (
    TEST_ID_TOKEN_SECRET,
    assert_collision_logged,
    expected_id_token,
)
from tracer.utils import langfuse_upsert, pii_scrubber, pii_settings
from tracer.utils.adapters.base import guess_provider
from tracer.utils.create_otel_span import create_single_otel_span
from tracer.views import langfuse_ingestion

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

INGESTION_URL = "/api/public/ingestion"
PROJECT_NAME = "Langfuse PII Project"
EMAIL = "jane.roe@example.com"
TOKEN = "<EMAIL_ADDRESS>"
# A value the stand-in analyzer fails on, as a broken engine would.
FAIL_MARKER = "zq7-scrub-fails"

TRACE_INPUT = {"question": f"Write to me at {EMAIL}"}
TRACE_OUTPUT = f"Sent a copy to {EMAIL}"
TRACE_METADATA = {"contact": EMAIL, "channel": "chat"}
OBS_INPUT = [{"role": "user", "content": f"My email is {EMAIL}"}]
OBS_OUTPUT = {"role": "assistant", "content": f"Noted, {EMAIL}"}
OBS_METADATA = {"note": f"reply to {EMAIL}"}
SCORE_COMMENT = f"The answer quoted {EMAIL}"
SCORE_STRING = f"resolved for {EMAIL}"
# A score whose numeric value field carries text instead.
SCORE_LABEL = f"escalated by {EMAIL}"


# ---------------------------------------------------------------------------
# Engines, project, client and payload
# ---------------------------------------------------------------------------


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


def _engines(monkeypatch, *, fail_on: str | None = None) -> mock.Mock:
    """Ready stand-in engines that recognise exactly ``EMAIL``. A text holding
    *fail_on* makes the analyzer raise. Returns the analyzer."""

    def find(*, text, **_kwargs):
        if fail_on is not None and fail_on in text:
            raise RuntimeError("analyzer failure")
        return [object()] if EMAIL in text else []

    def anonymize(*, text, **_kwargs):
        return SimpleNamespace(text=text.replace(EMAIL, TOKEN))

    analyzer = mock.Mock()
    analyzer.analyze = mock.Mock(side_effect=find)
    anonymizer = mock.Mock()
    anonymizer.anonymize = mock.Mock(side_effect=anonymize)
    monkeypatch.setattr(pii_scrubber, "_analyzer", analyzer)
    monkeypatch.setattr(pii_scrubber, "_anonymizer", anonymizer)
    monkeypatch.setattr(pii_scrubber, "_get_operator_config", lambda: {})
    return analyzer


def _project(organization, workspace, *, redact: bool) -> Project:
    # The only observe project of the workspace, so the view ingests into it.
    return Project.no_workspace_objects.create(
        name=PROJECT_NAME,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={"pii_redaction_enabled": redact},
    )


def _client(api_client, organization, workspace):
    """The client with a system key's pair in a Basic header, as the SDK sends."""
    key = OrgApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        type="system",
    )
    encoded = base64.b64encode(f"{key.api_key}:{key.secret_key}".encode()).decode(
        "ascii"
    )
    api_client.credentials(HTTP_AUTHORIZATION=f"Basic {encoded}")
    return api_client


def _trace_events(trace_id: str, obs_id: str, *, extra: str = "") -> list[dict]:
    """A trace, one generation (create + update) and a score on it, each
    carrying ``EMAIL``."""
    return [
        {
            "id": f"{trace_id}-trace",
            "type": "trace-create",
            "body": {
                "id": trace_id,
                "name": "support-chat",
                "input": {**TRACE_INPUT, "extra": extra} if extra else TRACE_INPUT,
                "output": TRACE_OUTPUT,
                "metadata": TRACE_METADATA,
            },
        },
        {
            "id": f"{obs_id}-create",
            "type": "generation-create",
            "body": {
                "id": obs_id,
                "traceId": trace_id,
                "name": "llm-call",
                "model": "gpt-4o",
                "startTime": "2026-01-01T10:00:00Z",
                "input": OBS_INPUT,
                "metadata": OBS_METADATA,
            },
        },
        {
            "id": f"{obs_id}-update",
            "type": "generation-update",
            "body": {
                "id": obs_id,
                "traceId": trace_id,
                "endTime": "2026-01-01T10:00:01Z",
                "output": OBS_OUTPUT,
            },
        },
        {
            "id": f"{trace_id}-score-event",
            "type": "score-create",
            "body": {
                "id": f"{trace_id}-score",
                "traceId": trace_id,
                "observationId": obs_id,
                "name": "helpfulness",
                "value": 0.9,
                "dataType": "NUMERIC",
                "stringValue": SCORE_STRING,
                "comment": SCORE_COMMENT,
            },
        },
    ]


def _post(client, events: list[dict]):
    return client.post(INGESTION_URL, {"batch": events}, format="json")


def _stored(organization):
    traces = list(Trace.no_workspace_objects.filter(project__organization=organization))
    spans = list(
        ObservationSpan.no_workspace_objects.filter(project__organization=organization)
    )
    return traces, spans


def _stored_scores(traces) -> list[EvalLogger]:
    return list(
        EvalLogger.no_workspace_objects.filter(trace_id__in=[t.id for t in traces])
    )


def _stored_text(traces, spans) -> str:
    rows = [
        {"input": t.input, "output": t.output, "metadata": t.metadata} for t in traces
    ]
    rows += [
        {
            "input": s.input,
            "output": s.output,
            "metadata": s.metadata,
            "span_attributes": s.span_attributes,
            "eval_attributes": s.eval_attributes,
        }
        for s in spans
    ]
    rows += [
        {"output_str": e.output_str, "eval_explanation": e.eval_explanation}
        for e in _stored_scores(traces)
    ]
    return json.dumps(rows, default=str)


def _assert_redacted(organization, project, response) -> None:
    assert response.status_code == 207, response.content
    traces, spans = _stored(organization)
    assert len(traces) == 1
    assert traces[0].project_id == project.id
    assert {s.id for s in spans} == {"obs-1", "root-trace-1"}

    trace = traces[0]
    assert trace.input == {"question": f"Write to me at {TOKEN}"}
    assert trace.output == f"Sent a copy to {TOKEN}"
    assert trace.metadata["contact"] == TOKEN

    obs = next(s for s in spans if s.id == "obs-1")
    assert obs.input == [{"role": "user", "content": f"My email is {TOKEN}"}]
    assert obs.output == {"role": "assistant", "content": f"Noted, {TOKEN}"}
    assert obs.metadata["note"] == f"reply to {TOKEN}"

    scores = _stored_scores(traces)
    assert len(scores) == 1
    assert scores[0].eval_explanation == f"The answer quoted {TOKEN}"
    assert scores[0].output_str == f"resolved for {TOKEN}"

    # Trace, root span, observation, score and every attribute derived from them.
    stored = _stored_text(traces, spans)
    assert EMAIL not in stored
    assert TOKEN in json.dumps(obs.span_attributes)
    assert TOKEN in json.dumps(obs.eval_attributes)


# ---------------------------------------------------------------------------
# Redaction on
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("enabled_by", ["project_flag", "settings_lookup"])
def test_redaction_on_stores_only_tokens(
    monkeypatch, api_client, organization, workspace, enabled_by
):
    _engines(monkeypatch)
    project = _project(organization, workspace, redact=enabled_by == "project_flag")
    if enabled_by == "settings_lookup":

        def enabled(projects, _org_id, _workspace_id=None):
            return {name: True for name, _type in projects}

        monkeypatch.setattr(langfuse_upsert, "get_pii_settings_for_projects", enabled)
    client = _client(api_client, organization, workspace)

    response = _post(client, _trace_events("trace-1", "obs-1"))

    _assert_redacted(organization, project, response)


def test_score_value_is_redacted_when_it_is_a_string(monkeypatch):
    _engines(monkeypatch)

    [redacted] = langfuse_upsert.redact_langfuse_traces(
        [{"id": "t", "scores": [{"value": SCORE_LABEL}, {"value": 0.9}]}], "p"
    )

    assert [s["value"] for s in redacted["scores"]] == [f"escalated by {TOKEN}", 0.9]


@pytest.mark.parametrize("redact", [True, False])
def test_names_tags_model_and_parameters_agree_in_every_copy(
    monkeypatch, api_client, organization, workspace, redact
):
    """The trace's name and tags and the observation's name, model and request
    parameters are stored in columns and copied into span attributes, and the
    provider is guessed from the model. A redacting project stores the same
    redacted value in the column and in every copy; another stores the value
    sent."""
    _engines(monkeypatch)
    _project(organization, workspace, redact=redact)
    client = _client(api_client, organization, workspace)
    events = _trace_events("trace-1", "obs-1")
    events[0]["body"].update({"name": f"chat for {EMAIL}", "tags": [f"by {EMAIL}"]})
    events[1]["body"].update(
        {
            "name": f"call for {EMAIL}",
            "model": f"gpt-4o {EMAIL}",
            "modelParameters": {"temperature": 0.2, "user": EMAIL},
        }
    )

    response = _post(client, events)

    assert response.status_code == 207, response.content
    traces, spans = _stored(organization)
    (trace,) = traces
    root = next(s for s in spans if s.id == "root-trace-1")
    obs = next(s for s in spans if s.id == "obs-1")
    value = TOKEN if redact else EMAIL
    tags = [f"by {value}"]
    assert trace.name == root.name == f"chat for {value}"
    # The upsert adds its own tag to the trace's column only.
    assert trace.tags == [*tags, "langfuse"]
    assert obs.name == f"call for {value}"
    assert obs.model == f"gpt-4o {value}"
    assert obs.provider == guess_provider(obs.model)
    assert obs.model_parameters == {"temperature": 0.2, "user": value}
    for attributes in (obs.span_attributes, obs.eval_attributes):
        assert attributes["tag.tags"] == tags
        assert attributes["llm.model_name"] == obs.model
        assert attributes["llm.provider"] == obs.provider
        assert attributes["llm.invocation_parameters"] == obs.model_parameters
    if redact:
        stored = [
            [trace.name, trace.tags, root.name, obs.name, obs.model],
            [obs.model_parameters, obs.span_attributes, obs.eval_attributes],
        ]
        assert EMAIL not in json.dumps(stored, default=str)


def test_a_redacted_name_or_model_longer_than_its_columns_is_cut(monkeypatch):
    """A token can be longer than the value it replaces. The text is cut to its
    columns when it is redacted, before the transformer copies it anywhere."""
    _engines(monkeypatch)
    name = f"{EMAIL} " + "n" * 2100
    model = f"{EMAIL} " + "m" * 300

    trace = {"id": "t", "name": name, "observations": [{"id": "o", "model": model}]}

    [redacted] = langfuse_upsert.redact_langfuse_traces([trace], "p")

    assert redacted["name"] == name.replace(EMAIL, TOKEN)[:2000]
    assert redacted["observations"][0]["model"] == model.replace(EMAIL, TOKEN)[:255]


# A value that is wholly one base64 data URI of a PNG image: its bytes start
# with the PNG signature, which a payload must carry to be kept as media (48
# bytes, so the payload needs no padding).
MEDIA_BYTES = b"\x89PNG\r\n\x1a\n" * 6
MEDIA_URI = "data:image/png;base64," + base64.b64encode(MEDIA_BYTES).decode("ascii")
# Text after a data URI prefix: scanned like any other text.
MEDIA_PREFIXED = f"data:image/png;base64,AAAA {EMAIL}"


def test_a_score_that_is_wholly_a_data_uri_is_stored_unchanged(
    monkeypatch, api_client, organization, workspace
):
    """A score whose value is wholly a data URI is stored byte for byte; one
    that only starts like a data URI is redacted like any other text."""
    analyzer = _engines(monkeypatch)
    _project(organization, workspace, redact=True)
    client = _client(api_client, organization, workspace)
    events = _trace_events("trace-1", "obs-1")
    score_event = events[-1]
    media_body = {**score_event["body"], "stringValue": MEDIA_URI}
    score_event["body"] = media_body
    events.append(
        {
            "id": "trace-1-score-2-event",
            "type": "score-create",
            "body": {
                **media_body,
                "id": "trace-1-score-2",
                "name": "image-check",
                "stringValue": MEDIA_PREFIXED,
            },
        }
    )

    response = _post(client, events)

    assert response.status_code == 207, response.content
    traces, spans = _stored(organization)
    assert len(traces) == 1
    stored = {s.eval_id: s.output_str for s in _stored_scores(traces)}
    assert stored == {
        "trace-1-score": MEDIA_URI,
        "trace-1-score-2": f"data:image/png;base64,AAAA {TOKEN}",
    }
    assert EMAIL not in _stored_text(traces, spans)
    scanned = [call.kwargs.get("text") for call in analyzer.analyze.call_args_list]
    assert MEDIA_URI not in scanned
    assert MEDIA_PREFIXED in scanned


def test_failed_trace_store_hides_the_value_and_keeps_the_others(
    monkeypatch, api_client, organization, workspace
):
    """One trace failing to store skips only that trace and logs no value."""
    _engines(monkeypatch)
    project = _project(organization, workspace, redact=True)
    client = _client(api_client, organization, workspace)
    failing = _trace_events("trace-2", "obs-2")
    successful = _trace_events("trace-1", "obs-1")
    store = langfuse_ingestion.upsert_langfuse_trace

    def store_or_fail(*, assembled_trace, **kwargs):
        # trace-2 fails to store, with an error whose text quotes a raw value.
        if assembled_trace["id"] == "trace-2":
            raise ValueError(f"cannot store escalated by {EMAIL}")
        return store(assembled_trace=assembled_trace, **kwargs)

    monkeypatch.setattr(langfuse_ingestion, "upsert_langfuse_trace", store_or_fail)

    with capture_logs() as logs:
        # The failing trace comes first: the trace after it is still stored.
        response = _post(client, failing + successful)

    _assert_redacted(organization, project, response)
    assert not EvalLogger.no_workspace_objects.filter(eval_id="trace-2-score").exists()

    content = response.content.decode()
    assert EMAIL not in content
    assert "escalated by" not in content
    body = response.json()
    assert body["errors"] == [
        {"id": event["id"], "status": 500, "message": "Failed to persist trace event."}
        for event in failing
    ]
    assert body["successes"] == [
        {"id": event["id"], "status": 201} for event in successful
    ]

    failed = [e for e in logs if e["event"] == "langfuse_ingestion_trace_failed"]
    assert len(failed) == 1
    assert failed[0]["trace_id"] == "trace-2"
    # capture_logs keeps event fields but never renders a traceback, so these
    # two checks are what keep the exception text out of the logs.
    assert failed[0]["error_type"] == "ValueError"
    assert "exc_info" not in failed[0]
    logged = json.dumps(logs, default=str)
    assert EMAIL not in logged
    assert "escalated by" not in logged


# ---------------------------------------------------------------------------
# Redaction off
# ---------------------------------------------------------------------------


def test_redaction_off_stores_the_payload_unchanged(
    monkeypatch, api_client, organization, workspace
):
    analyzer = _engines(monkeypatch)
    project = _project(organization, workspace, redact=False)
    lookup = mock.Mock(wraps=langfuse_upsert.get_pii_settings_for_projects)
    monkeypatch.setattr(langfuse_upsert, "get_pii_settings_for_projects", lookup)
    client = _client(api_client, organization, workspace)

    response = _post(client, _trace_events("trace-1", "obs-1"))

    assert response.status_code == 207, response.content
    # The batch ingest path's lookup, sent as that path sends it; the trace type
    # does not narrow it.
    lookup.assert_called_once_with(
        {(PROJECT_NAME, "observe")}, str(organization.id), workspace.id
    )
    analyzer.analyze.assert_not_called()

    traces, spans = _stored(organization)
    assert len(traces) == 1
    assert traces[0].project_id == project.id
    trace = traces[0]
    assert trace.input == TRACE_INPUT
    assert trace.output == TRACE_OUTPUT
    assert {k: trace.metadata[k] for k in TRACE_METADATA} == TRACE_METADATA
    obs = next(s for s in spans if s.id == "obs-1")
    assert obs.input == OBS_INPUT
    assert obs.output == OBS_OUTPUT
    assert obs.metadata == OBS_METADATA
    scores = _stored_scores(traces)
    assert len(scores) == 1
    assert scores[0].eval_explanation == SCORE_COMMENT
    assert scores[0].output_str == SCORE_STRING
    assert TOKEN not in _stored_text(traces, spans)


@pytest.mark.parametrize("redact", [False, True])
@override_settings(ID_TOKEN_SECRET="")
def test_update_in_a_later_request_keeps_the_stored_fields(
    monkeypatch, api_client, organization, workspace, redact
):
    analyzer = _engines(monkeypatch)
    analyzer.analyze.side_effect = _find_hits
    _project(organization, workspace, redact=redact)
    client = _client(api_client, organization, workspace)
    trace_event, create, update = _trace_events("trace-1", "obs-1")[:3]
    update["body"]["usage"] = {"input": 5, "output": 3}

    first = _post(client, [trace_event, create])
    traces, spans = _stored(organization)
    stored_input = next(s for s in spans if s.id == "obs-1").input
    second = _post(client, [update])

    assert (first.status_code, second.status_code) == (207, 207)
    traces, spans = _stored(organization)
    trace = traces[0]
    assert trace.name == "support-chat"
    assert trace.input is not None
    obs = next(s for s in spans if s.id == "obs-1")
    assert (obs.name, obs.model) == ("llm-call", "gpt-4o")
    assert obs.input == stored_input is not None
    assert obs.start_time is not None
    assert obs.output is not None
    assert (obs.prompt_tokens, obs.completion_tokens) == (5, 3)
    # The legacy ``usage`` is priced with the stored model, as in one request.
    assert obs.cost > 0
    assert obs.span_attributes["fi.cost.kind"] == "estimated"
    assert obs.latency_ms == 1000
    assert obs.span_attributes["llm.model_name"] == "gpt-4o"
    root = next(s for s in spans if s.id == "root-trace-1")
    assert root.name == "support-chat"
    if not redact:
        assert (trace.input, obs.input, obs.output) == (
            TRACE_INPUT,
            OBS_INPUT,
            OBS_OUTPUT,
        )


def _session_trace_event(session_id: str | None) -> dict:
    return {
        "id": "trace-1-session",
        "type": "trace-create",
        "body": {"id": "trace-1", "sessionId": session_id},
    }


@override_settings(ID_TOKEN_SECRET="")
def test_a_session_dropped_by_redaction_is_cleared_from_stored_spans(
    monkeypatch, api_client, organization, workspace
):
    analyzer = _engines(monkeypatch)
    analyzer.analyze.side_effect = _find_hits
    project = _project(organization, workspace, redact=False)
    client = _client(api_client, organization, workspace)
    trace_event, create, update = _trace_events("trace-1", "obs-1")[:3]
    trace_event["body"]["sessionId"] = f"sess-{EMAIL}"
    assert _post(client, [trace_event, create]).status_code == 207
    obs = ObservationSpan.no_workspace_objects.get(id="obs-1")
    assert obs.span_attributes["session.id"] == f"sess-{EMAIL}"
    assert Trace.no_workspace_objects.get(pk=obs.trace_id).session_id is not None

    project.metadata = {"pii_redaction_enabled": True}
    project.save(update_fields=["metadata"])
    response = _post(client, [_session_trace_event(f"sess-{EMAIL}"), update])

    assert response.status_code == 207, response.content
    obs = ObservationSpan.no_workspace_objects.get(id="obs-1")
    assert "session.id" not in obs.span_attributes
    assert "session.id" not in obs.eval_attributes
    assert obs.name == "llm-call"
    # The trace drops its session together with its spans.
    assert Trace.no_workspace_objects.get(pk=obs.trace_id).session_id is None


def test_a_null_session_id_keeps_the_stored_session(
    monkeypatch, api_client, organization, workspace
):
    _engines(monkeypatch)
    _project(organization, workspace, redact=False)
    client = _client(api_client, organization, workspace)
    trace_event, create, update = _trace_events("trace-1", "obs-1")[:3]
    trace_event["body"]["sessionId"] = "sess-42"
    assert _post(client, [trace_event, create]).status_code == 207

    response = _post(client, [_session_trace_event(None), update])

    assert response.status_code == 207, response.content
    obs = ObservationSpan.no_workspace_objects.get(id="obs-1")
    assert obs.span_attributes["session.id"] == "sess-42"
    assert Trace.no_workspace_objects.get(pk=obs.trace_id).session_id is not None


# ---------------------------------------------------------------------------
# Scrub failure: nothing of the request is stored
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("failure", ["scrub_raises", "engines_unavailable"])
def test_scrub_failure_stores_nothing_and_returns_an_error(
    monkeypatch, api_client, organization, workspace, failure
):
    _engines(monkeypatch, fail_on=FAIL_MARKER)
    if failure == "engines_unavailable":
        monkeypatch.setattr(pii_scrubber, "_ensure_engines", lambda: False)
    _project(organization, workspace, redact=True)
    client = _client(api_client, organization, workspace)
    # The first trace scrubs cleanly; only the second one fails.
    events = _trace_events("trace-1", "obs-1")
    events += _trace_events("trace-2", "obs-2", extra=f"{FAIL_MARKER} {EMAIL}")

    with capture_logs() as logs:
        response = _post(client, events)

    assert response.status_code == 503
    assert EMAIL not in response.content.decode()
    assert FAIL_MARKER not in response.content.decode()
    traces, spans = _stored(organization)
    assert traces == []
    assert spans == []
    assert not EvalLogger.no_workspace_objects.filter(
        eval_id__in=["trace-1-score", "trace-2-score"]
    ).exists()

    failed = [e for e in logs if e["event"] == "langfuse_ingestion_pii_scrub_failed"]
    assert len(failed) == 1
    assert "exc_info" not in failed[0]
    logged = json.dumps(logs, default=str)
    assert EMAIL not in logged
    assert FAIL_MARKER not in logged


def test_unexpected_scrub_error_stores_nothing_and_hides_the_value(
    monkeypatch, api_client, organization, workspace
):
    """An error other than PIIScrubError is converted without its text."""
    _engines(monkeypatch)
    _project(organization, workspace, redact=True)

    def broken(_value, **_kwargs):
        raise ValueError(f"cannot scrub {EMAIL}")

    monkeypatch.setattr(langfuse_upsert, "scrub_pii_in_value", broken)
    client = _client(api_client, organization, workspace)

    with capture_logs() as logs:
        response = _post(client, _trace_events("trace-1", "obs-1"))

    assert response.status_code == 503
    assert EMAIL not in response.content.decode()
    traces, spans = _stored(organization)
    assert traces == []
    assert spans == []
    logged = json.dumps(logs, default=str)
    assert "langfuse_ingestion_pii_scrub_failed" in logged
    assert EMAIL not in logged


def test_unreadable_project_metadata_redacts():
    """A project flag that cannot be read turns redaction on without a lookup."""
    project = SimpleNamespace(metadata=["not", "a", "dict"])
    with mock.patch.object(langfuse_upsert, "get_pii_settings_for_projects") as lookup:
        assert langfuse_upsert.langfuse_pii_redaction_enabled(project) is True
    lookup.assert_not_called()


def test_a_project_without_a_workspace_is_read_among_projects_without_one():
    project = SimpleNamespace(
        name=PROJECT_NAME,
        trace_type="observe",
        organization_id="org1",
        workspace_id=None,
        metadata={},
    )
    with mock.patch.object(
        langfuse_upsert,
        "get_pii_settings_for_projects",
        return_value={PROJECT_NAME: True},
    ) as lookup:
        assert langfuse_upsert.langfuse_pii_redaction_enabled(project) is True
    lookup.assert_called_once_with(
        {(PROJECT_NAME, "observe")}, "org1", pii_settings.NULL_WORKSPACE
    )


def test_redact_langfuse_traces_drops_the_cause():
    """The converted error has no cause or context that could quote the value."""
    with (
        mock.patch.object(pii_scrubber, "_ensure_engines", return_value=True),
        mock.patch.object(
            langfuse_upsert,
            "scrub_pii_in_value",
            side_effect=ValueError(f"cannot scrub {EMAIL}"),
        ),
        pytest.raises(pii_scrubber.PIIScrubError) as caught,
    ):
        langfuse_upsert.redact_langfuse_traces([{"id": "t", "input": EMAIL}], "p")

    assert EMAIL not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__ is True


# ---------------------------------------------------------------------------
# The end user: its row and id are derived from the trace's userId
# ---------------------------------------------------------------------------


def _find_hits(*, text, **_kwargs):
    """Each ``EMAIL`` in *text* as a hit with its place, as the id scrub reads
    it."""
    return [
        SimpleNamespace(
            entity_type="EMAIL_ADDRESS", start=hit.start(), end=hit.end(), score=1
        )
        for hit in re.finditer(re.escape(EMAIL), text)
    ]


@override_settings(ID_TOKEN_SECRET="")
def test_colliding_observation_ids_refuse_the_ingestion_request(
    monkeypatch, api_client, organization, workspace
):
    analyzer = _engines(monkeypatch)
    analyzer.analyze.side_effect = _find_hits
    project = _project(organization, workspace, redact=True)
    events = _trace_events("trace-1", EMAIL) + _trace_events("trace-2", TOKEN)
    client = _client(api_client, organization, workspace)
    with capture_logs() as logs:
        response = _post(client, events)

    assert_collision_logged(logs, project, EMAIL, TOKEN, count=2)
    assert response.status_code == 400, response.content
    assert b"Observation ids must remain distinct" in response.content
    assert EMAIL.encode() not in response.content
    assert _stored(organization) == ([], [])


@pytest.mark.parametrize("field", ["id", "parentObservationId", "observationId"])
@pytest.mark.parametrize("value", [EMAIL, TOKEN])
@override_settings(ID_TOKEN_SECRET="")
def test_plain_observation_ids_and_references_refuse_a_later_request(
    monkeypatch, api_client, organization, workspace, field, value
):
    analyzer = _engines(monkeypatch)
    analyzer.analyze.side_effect = _find_hits
    project = _project(organization, workspace, redact=True)
    client = _client(api_client, organization, workspace)
    first = _post(client, _trace_events("trace-1", "first-observation"))
    assert first.status_code == 207, first.content

    events = _trace_events("trace-2", value if field == "id" else "obs-2")
    if field == "id":
        events.pop()  # No score reference: the observation alone must refuse the write.
    elif field == "parentObservationId":
        events[1]["body"][field] = value
    else:
        events[-1]["body"][field] = value
    with capture_logs() as logs:
        response = _post(client, events)

    assert response.status_code == 400, response.content
    assert EMAIL.encode() not in response.content
    assert_collision_logged(logs, project, EMAIL, TOKEN)
    traces, spans = _stored(organization)
    assert [t.external_id for t in traces] == ["trace-1"]
    assert {s.pk for s in spans} == {"root-trace-1", "first-observation"}
    assert {s.trace_id for s in spans} == {traces[0].pk}
    assert [score.eval_id for score in _stored_scores(traces)] == ["trace-1-score"]


@pytest.mark.parametrize("redact", [True, False])
@override_settings(ID_TOKEN_SECRET="")
def test_legacy_plain_span_is_not_matched_by_a_literal_observation(
    monkeypatch, api_client, organization, workspace, redact
):
    _engines(monkeypatch)
    project = _project(organization, workspace, redact=redact)
    trace = Trace.objects.create(project=project)
    # A previous OTLP worker could insert this PK; current plain mode cannot.
    ObservationSpan.objects.create(
        id=TOKEN, project=project, trace=trace, observation_type="llm", name="original"
    )
    client = _client(api_client, organization, workspace)
    with capture_logs() as logs:
        response = _post(client, _trace_events("later", TOKEN))
    assert response.status_code == 400, response.content
    assert_collision_logged(logs, project, TOKEN)
    traces, spans = _stored(organization)
    assert [t.pk for t in traces] == [trace.pk]
    assert [(s.pk, s.trace_id, s.name) for s in spans] == [
        (TOKEN, trace.pk, "original")
    ]
    assert not _stored_scores(traces)


@pytest.mark.parametrize("root", [False, True], ids=["observation", "synthetic-root"])
@override_settings(ID_TOKEN_SECRET=TEST_ID_TOKEN_SECRET)
def test_otlp_span_cannot_be_replaced_by_langfuse_literal(
    monkeypatch, api_client, organization, workspace, user, root
):
    analyzer = _engines(monkeypatch)
    analyzer.analyze.side_effect = _find_hits
    project = _project(organization, workspace, redact=True)
    raw = {
        "trace_id": uuid.uuid4().hex,
        "span_id": f"root-{EMAIL}" if root else EMAIL,
        "name": "original",
        "project_name": project.name,
        "project_type": "observe",
        "start_time": 1_700_000_000_000_000_000,
        "end_time": 1_700_000_001_000_000_000,
        "resource": {"attributes": {}},
        "attributes": {"fi.span.kind": "CHAIN"},
        "events": [],
        "status": "OK",
    }
    span = create_single_otel_span(raw, organization.pk, user.pk, workspace.pk)
    span.refresh_from_db()
    token = expected_id_token(project, EMAIL)
    expected_pk = f"root-{token}" if root else token
    assert span.pk == expected_pk
    client = _client(api_client, organization, workspace)
    if root:
        events = _trace_events(token, "other-observation")
    else:
        events = _trace_events("later", token)
    with capture_logs() as logs:
        response = _post(client, events)
    assert response.status_code == 400, response.content
    assert_collision_logged(logs, project, EMAIL, token)
    traces, spans = _stored(organization)
    assert [t.pk for t in traces] == [span.trace_id]
    assert [(s.pk, s.trace_id, s.name) for s in spans] == [
        (expected_pk, span.trace_id, "original")
    ]
    assert not _stored_scores(traces)


@override_settings(ID_TOKEN_SECRET=TEST_ID_TOKEN_SECRET)
def test_ambiguous_trace_is_atomic_beside_an_accepted_trace(
    monkeypatch, api_client, organization, workspace
):
    analyzer = _engines(monkeypatch)
    analyzer.analyze.side_effect = _find_hits
    project = _project(organization, workspace, redact=True)
    client = _client(api_client, organization, workspace)
    events = _trace_events("ordinary", "ordinary-obs") + _trace_events("changed", EMAIL)
    events.append(
        {
            "id": "another-event",
            "type": "span-create",
            "body": {"id": "different-id", "traceId": "changed"},
        }
    )

    # Model a truncated digest collision independently of the token-shape rule.
    def stored(value, project_pk):
        return "same-stored-id" if value in (EMAIL, "different-id") else value

    monkeypatch.setattr(langfuse_upsert, "redact_span_id", stored)
    with capture_logs() as logs:
        response = _post(client, events)
    assert response.status_code == 207, response.content
    assert len(response.json()["errors"]) == 5
    assert_collision_logged(logs, project, EMAIL)
    traces, spans = _stored(organization)
    assert [t.external_id for t in traces] == ["ordinary"]
    assert {s.pk for s in spans} == {"root-ordinary", "ordinary-obs"}
    assert [s.eval_id for s in _stored_scores(traces)] == ["ordinary-score"]


@pytest.mark.parametrize("redact", [True, False])
@override_settings(ID_TOKEN_SECRET=TEST_ID_TOKEN_SECRET)
def test_observation_tree_and_score_keep_their_ids_on_repeat_ingestion(
    monkeypatch, api_client, organization, workspace, redact
):
    analyzer = _engines(monkeypatch)
    analyzer.analyze.side_effect = _find_hits
    project = _project(organization, workspace, redact=redact)
    client = _client(api_client, organization, workspace)
    parent, child = f"parent:{EMAIL}", f"child:{EMAIL}"
    events = _trace_events("trace-1", parent)
    events[-1]["body"]["observationId"] = child
    child_body = {"id": child, "traceId": "trace-1", "parentObservationId": parent}
    events.append({"id": "child-event", "type": "span-create", "body": child_body})
    value = expected_id_token(project, EMAIL) if redact else EMAIL
    parent_id, child_id = f"parent:{value}", f"child:{value}"
    identities = []
    for name in ("first", "second"):
        child_body["name"] = name
        response = _post(client, events)
        assert response.status_code == 207, response.content
        traces, spans = _stored(organization)
        (trace,) = traces
        by_id = {s.pk: s for s in spans}
        assert by_id.keys() == {parent_id, child_id, "root-trace-1"}
        assert by_id[parent_id].parent_span_id == "root-trace-1"
        assert by_id[child_id].parent_span_id == parent_id
        assert by_id[child_id].name == name
        (score,) = _stored_scores(traces)
        assert score.observation_span_id == child_id
        identities.append((trace.pk, score.pk))
    assert identities[0] == identities[1]


@pytest.mark.parametrize("redact", [True, False])
@pytest.mark.parametrize("secret", [TEST_ID_TOKEN_SECRET, ""], ids=["keyed", "plain"])
def test_the_user_id_matches_the_otlp_paths(
    monkeypatch, api_client, organization, workspace, redact, secret
):
    """The stored end user and its span references use the same redacted id."""
    analyzer = _engines(monkeypatch)
    analyzer.analyze.side_effect = _find_hits
    project = _project(organization, workspace, redact=redact)
    client = _client(api_client, organization, workspace)
    events = _trace_events("trace-1", "obs-1")
    events[0]["body"]["userId"] = f"user-{EMAIL}"

    with (
        override_settings(ID_TOKEN_SECRET=secret),
        mock.patch.object(
            langfuse_upsert, "CuratedEndUser", wraps=CuratedEndUser
        ) as curated,
    ):
        response = _post(client, events)

    assert response.status_code == 207, response.content
    token = expected_id_token(project, EMAIL) if secret else TOKEN
    user_id = f"user-{token if redact else EMAIL}"
    _traces, spans = _stored(organization)
    assert {s.id for s in spans} == {"obs-1", "root-trace-1"}
    obs = next(s for s in spans if s.id == "obs-1")
    assert obs.span_attributes["user.id"] == user_id
    assert obs.eval_attributes["user.id"] == user_id
    if redact and not secret:
        # Every user's id becomes the same plain token: no end user is kept.
        curated.assert_not_called()
        assert [s.end_user_id for s in spans] == [None, None]
        return
    row = curated.call_args.kwargs
    assert row["user_id"] == user_id
    end_user_id = deterministic_end_user_id(
        str(project.id), organization.id, user_id, "custom"
    )
    assert row["end_user_id"] == end_user_id
    for span in spans:
        assert str(span.end_user_id) == str(end_user_id)


# A second user's email, recognised by ``_find_users`` alone.
OTHER_EMAIL = "sam.poe@example.org"


def _find_users(*, text, **_kwargs):
    """Each ``EMAIL`` and ``OTHER_EMAIL`` in *text* as a hit with its place."""
    return [
        SimpleNamespace(
            entity_type="EMAIL_ADDRESS", start=hit.start(), end=hit.end(), score=1
        )
        for email in (EMAIL, OTHER_EMAIL)
        for hit in re.finditer(re.escape(email), text)
    ]


def _end_user_drops(logs) -> list[dict]:
    return [entry for entry in logs if entry["event"] == "span_end_user_dropped"]


@pytest.mark.parametrize("secret", [TEST_ID_TOKEN_SECRET, ""], ids=["keyed", "plain"])
def test_two_redacted_users_keep_end_users_only_with_a_key(
    monkeypatch, api_client, organization, workspace, secret
):
    """Two traces of two users whose ids redaction changes. Without a key both
    ids become the same plain token, so no span of either trace keeps an end
    user and no end user row is written; with a key each keeps its own."""
    analyzer = _engines(monkeypatch)
    analyzer.analyze.side_effect = _find_users
    project = _project(organization, workspace, redact=True)
    client = _client(api_client, organization, workspace)
    first = _trace_events("trace-1", "obs-1")
    second = _trace_events("trace-2", "obs-2")
    first[0]["body"]["userId"] = EMAIL
    second[0]["body"]["userId"] = OTHER_EMAIL

    with (
        override_settings(ID_TOKEN_SECRET=secret),
        mock.patch.object(
            langfuse_upsert, "CuratedEndUser", wraps=CuratedEndUser
        ) as curated,
        capture_logs() as logs,
    ):
        response = _post(client, first + second)

    assert response.status_code == 207, response.content
    _traces, spans = _stored(organization)
    assert {s.id for s in spans} == {"obs-1", "obs-2", "root-trace-1", "root-trace-2"}
    if not secret:
        curated.assert_not_called()
        assert [s.end_user_id for s in spans] == [None] * 4
        for obs in (s for s in spans if s.id.startswith("obs-")):
            assert obs.span_attributes["user.id"] == TOKEN
        assert (
            _end_user_drops(logs)
            == [
                {
                    "event": "span_end_user_dropped",
                    "log_level": "warning",
                    "project_id": str(project.pk),
                    "reason": "end_user_id_redacted",
                }
            ]
            * 4
        )
        return
    identities = {
        str(
            deterministic_end_user_id(
                str(project.id),
                organization.id,
                expected_id_token(project, email),
                "custom",
            )
        )
        for email in (EMAIL, OTHER_EMAIL)
    }
    assert len(identities) == 2
    rows = {str(call.kwargs["end_user_id"]) for call in curated.call_args_list}
    assert rows == identities
    assert {str(s.end_user_id) for s in spans} == identities
    assert _end_user_drops(logs) == []


@override_settings(ID_TOKEN_SECRET="")
def test_a_plain_user_id_left_as_sent_keeps_its_end_user(
    monkeypatch, api_client, organization, workspace
):
    analyzer = _engines(monkeypatch)
    analyzer.analyze.side_effect = _find_users
    project = _project(organization, workspace, redact=True)
    client = _client(api_client, organization, workspace)
    events = _trace_events("trace-1", "obs-1")
    events[0]["body"]["userId"] = "customer-42"

    with (
        mock.patch.object(
            langfuse_upsert, "CuratedEndUser", wraps=CuratedEndUser
        ) as curated,
        capture_logs() as logs,
    ):
        response = _post(client, events)

    assert response.status_code == 207, response.content
    end_user_id = deterministic_end_user_id(
        str(project.id), organization.id, "customer-42", "custom"
    )
    assert curated.call_args.kwargs["end_user_id"] == end_user_id
    _traces, spans = _stored(organization)
    assert {str(s.end_user_id) for s in spans} == {str(end_user_id)}
    assert _end_user_drops(logs) == []


@pytest.mark.parametrize("redact", [True, False])
@override_settings(ID_TOKEN_SECRET=TEST_ID_TOKEN_SECRET)
def test_a_sent_end_user_drop_mark_is_not_kept(monkeypatch, redact):
    """Only redaction marks a trace that keeps no end user: a trace that arrives
    with the mark loses it."""
    analyzer = _engines(monkeypatch)
    analyzer.analyze.side_effect = _find_users
    mark = langfuse_upsert._END_USER_DROPPED
    trace = {"id": "trace-1", "userId": "customer-42", mark: True}

    (stored,) = langfuse_upsert.redact_langfuse_traces([trace], "p", redact=redact)

    assert mark not in stored
    assert stored["userId"] == "customer-42"


# ---------------------------------------------------------------------------
# The session: its row and id are derived from the trace's sessionId
# ---------------------------------------------------------------------------


def _session_drops(logs) -> list[dict]:
    return [entry for entry in logs if entry["event"] == "span_session_dropped"]


@pytest.mark.parametrize("secret", [TEST_ID_TOKEN_SECRET, ""], ids=["keyed", "plain"])
def test_the_session_id_matches_the_otlp_paths(
    monkeypatch, api_client, organization, workspace, secret
):
    """A sessionId redaction changes gets the OTLP paths' session token. Without
    a key it would be a plain token distinct sessions share, so that trace keeps
    no session; a sessionId redaction leaves as sent keeps its session."""
    analyzer = _engines(monkeypatch)
    analyzer.analyze.side_effect = _find_hits
    project = _project(organization, workspace, redact=True)
    client = _client(api_client, organization, workspace)
    first = _trace_events("trace-1", "obs-1")
    second = _trace_events("trace-2", "obs-2")
    first[0]["body"]["sessionId"] = f"sess-{EMAIL}"
    second[0]["body"]["sessionId"] = "sess-42"

    with (
        override_settings(ID_TOKEN_SECRET=secret),
        mock.patch.object(
            langfuse_upsert, "CuratedSession", wraps=CuratedSession
        ) as curated,
        capture_logs() as logs,
    ):
        response = _post(client, first + second)

    assert response.status_code == 207, response.content
    traces, spans = _stored(organization)
    by_trace = {t.external_id: t for t in traces}
    obs = {s.id: s for s in spans}
    kept = deterministic_trace_session_id(project.id, "sess-42")
    assert by_trace["trace-2"].session_id == kept
    assert obs["obs-2"].span_attributes["session.id"] == "sess-42"
    curated_ids = [
        call.kwargs["external_session_id"] for call in curated.call_args_list
    ]
    assert EMAIL not in _stored_text(traces, spans)
    assert EMAIL not in json.dumps(curated_ids + logs, default=str)
    if not secret:
        assert by_trace["trace-1"].session_id is None
        assert "session.id" not in obs["obs-1"].span_attributes
        assert curated_ids == ["sess-42"]
        assert _session_drops(logs) == [
            {
                "event": "span_session_dropped",
                "log_level": "warning",
                "project_id": str(project.pk),
                "reason": "session_id_redacted",
            }
        ]
        return
    session_id = f"sess-{expected_id_token(project, EMAIL)}"
    assert by_trace["trace-1"].session_id == deterministic_trace_session_id(
        project.id, session_id
    )
    assert obs["obs-1"].span_attributes["session.id"] == session_id
    assert sorted(curated_ids) == sorted([session_id, "sess-42"])
    assert _session_drops(logs) == []


# ---------------------------------------------------------------------------
# Settings lookup failure: unknown means redact
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("failure", ["lookup_raises", "database_fails"])
def test_settings_lookup_failure_redacts(
    monkeypatch, api_client, organization, workspace, failure
):
    _engines(monkeypatch)
    # The project's own flag is off: only the failure can turn redaction on.
    project = _project(organization, workspace, redact=False)

    def fail(*_args, **_kwargs):
        raise RuntimeError("settings unavailable")

    if failure == "lookup_raises":
        monkeypatch.setattr(langfuse_upsert, "get_pii_settings_for_projects", fail)
    else:
        monkeypatch.setattr(pii_settings, "_lookup", fail)
    client = _client(api_client, organization, workspace)

    response = _post(client, _trace_events("trace-1", "obs-1"))

    _assert_redacted(organization, project, response)


@override_settings(ID_TOKEN_SECRET=TEST_ID_TOKEN_SECRET)
def test_off_to_on_replay_migrates_legacy_observation_and_attaches_early_score(
    monkeypatch, api_client, organization, workspace
):
    """Turning redaction on after storing raw-ID observations attaches an early
    score-only delivery to the legacy row and migrates the row + links on replay."""
    analyzer = _engines(monkeypatch)
    analyzer.analyze.side_effect = _find_hits
    project = _project(organization, workspace, redact=False)
    client = _client(api_client, organization, workspace)
    events = _trace_events("trace-legacy", EMAIL)
    events[1]["body"]["name"] = "parent-v1"
    child_body = {
        "id": "obs-child",
        "traceId": "trace-legacy",
        "parentObservationId": EMAIL,
        "name": "child-v1",
    }
    events.append({"id": "child-event", "type": "span-create", "body": child_body})

    first_resp = _post(client, events)
    assert first_resp.status_code == 207, first_resp.content
    assert ObservationSpan.no_workspace_objects.filter(id=EMAIL).exists()

    project.metadata = {"pii_redaction_enabled": True}
    project.save(update_fields=["metadata"])

    early_score = [
        {
            "id": "early-score-event",
            "type": "score-create",
            "body": {
                "id": "score-early",
                "traceId": "trace-legacy",
                "observationId": EMAIL,
                "name": "early",
                "value": 0.9,
            },
        }
    ]
    score_resp = _post(client, early_score)
    assert score_resp.status_code == 207, score_resp.content
    assert EvalLogger.no_workspace_objects.filter(
        eval_id="score-early", observation_span_id=EMAIL
    ).exists()

    events[1]["body"]["name"] = "parent-v2"
    child_body["name"] = "child-v2"
    replay_resp = _post(client, events)
    assert replay_resp.status_code == 207, replay_resp.content

    keyed_parent = expected_id_token(project, EMAIL)
    traces, spans = _stored(organization)
    (trace,) = traces
    by_id = {s.pk: s for s in spans}
    assert by_id.keys() == {keyed_parent, "obs-child", "root-trace-legacy"}
    assert not ObservationSpan.all_objects.filter(id=EMAIL).exists()
    assert by_id[keyed_parent].name == "parent-v2"
    assert by_id["obs-child"].parent_span_id == keyed_parent
    assert by_id["obs-child"].name == "child-v2"
    scores = {s.eval_id: s.observation_span_id for s in _stored_scores([trace])}
    assert scores == {
        "trace-legacy-score": keyed_parent,
        "score-early": keyed_parent,
    }


def _legacy_rows(monkeypatch, api_client, organization, workspace):
    """A trace stored with redaction off, whose generation id is ``EMAIL`` and
    whose child span points at it; then redaction is turned on. Returns the
    project, the client and the events, to send again."""
    analyzer = _engines(monkeypatch)
    analyzer.analyze.side_effect = _find_hits
    project = _project(organization, workspace, redact=False)
    client = _client(api_client, organization, workspace)
    events = _trace_events("trace-legacy", EMAIL)
    events.append(
        {
            "id": "child-event",
            "type": "span-create",
            "body": {
                "id": "obs-child",
                "traceId": "trace-legacy",
                "parentObservationId": EMAIL,
                "name": "child",
            },
        }
    )
    response = _post(client, events)
    assert response.status_code == 207, response.content
    assert ObservationSpan.no_workspace_objects.filter(id=EMAIL).exists()
    project.metadata = {"pii_redaction_enabled": True}
    project.save(update_fields=["metadata"])
    return project, client, events


# Columns no Langfuse payload carries: set on the stored row by users, evals
# or other writers, and kept when the row moves to its redacted id.
_LEGACY_ONLY_COLUMNS = {
    "tags": ["vip", "reviewed"],
    "span_events": [{"name": "retry"}],
    "resource_attributes": {"service.name": "support-bot"},
    "input_images": ["https://example.test/a.png"],
    "eval_input": ["checked"],
    "eval_status": "Completed",
    "status_message": "kept",
    "operation_name": "chat",
}


@override_settings(ID_TOKEN_SECRET=TEST_ID_TOKEN_SECRET)
def test_off_to_on_replay_keeps_columns_the_payload_does_not_carry(
    monkeypatch, api_client, organization, workspace
):
    """The migrated row keeps the legacy row's columns and its created_at."""
    project, client, events = _legacy_rows(
        monkeypatch, api_client, organization, workspace
    )
    org_user_id = uuid.uuid4()
    created_at = timezone.now() - timedelta(days=30)
    ObservationSpan.no_workspace_objects.filter(id=EMAIL).update(
        org_user_id=org_user_id, created_at=created_at, **_LEGACY_ONLY_COLUMNS
    )

    response = _post(client, events)

    assert response.status_code == 207, response.content
    keyed = expected_id_token(project, EMAIL)
    assert not ObservationSpan.all_objects.filter(id=EMAIL).exists()
    span = ObservationSpan.no_workspace_objects.get(id=keyed)
    for column, value in _LEGACY_ONLY_COLUMNS.items():
        assert getattr(span, column) == value, column
    assert span.org_user_id == org_user_id
    assert span.created_at == created_at
    assert span.input == [{"role": "user", "content": f"My email is {TOKEN}"}]
    child = ObservationSpan.no_workspace_objects.get(id="obs-child")
    assert child.parent_span_id == keyed


def _queue_scores(project, organization, workspace, user, spans):
    """For each of *spans*, a queue item of one queue and a score with the same
    label, annotator and queue item (the first span's item)."""
    queue = AnnotationQueue.objects.create(
        name="Queue", organization=organization, workspace=workspace
    )
    label = AnnotationsLabels.objects.create(
        name="Quality",
        type=AnnotationTypeChoices.STAR.value,
        settings={"no_of_stars": 5},
        organization=organization,
        workspace=workspace,
        project=project,
    )
    items = [
        QueueItem.objects.create(
            queue=queue,
            source_type="observation_span",
            observation_span=span,
            organization=organization,
            workspace=workspace,
        )
        for span in spans
    ]
    scores = [
        Score.objects.create(
            source_type="observation_span",
            observation_span=span,
            label=label,
            value={"rating": rating},
            score_source="HUMAN",
            annotator=user,
            queue_item=items[0],
            organization=organization,
            workspace=workspace,
        )
        for rating, span in enumerate(spans, start=1)
    ]
    return items, scores


@override_settings(ID_TOKEN_SECRET=TEST_ID_TOKEN_SECRET)
def test_off_to_on_replay_moves_conflicting_links_without_failing(
    monkeypatch, api_client, organization, workspace, user
):
    """A raw-id row and its token row both holding the same score and queue
    entry: the replay succeeds, and the legacy links move soft-deleted."""
    project, client, events = _legacy_rows(
        monkeypatch, api_client, organization, workspace
    )
    keyed = expected_id_token(project, EMAIL)
    legacy = ObservationSpan.no_workspace_objects.get(id=EMAIL)
    legacy.tags = ["legacy-tag"]
    legacy.save(update_fields=["tags"])
    token_row = ObservationSpan.no_workspace_objects.create(
        id=keyed,
        project=project,
        trace=legacy.trace,
        name="token-row",
        observation_type=legacy.observation_type,
        tags=["token-tag"],
    )
    items, scores = _queue_scores(
        project, organization, workspace, user, [token_row, legacy]
    )

    response = _post(client, events)

    assert response.status_code == 207, response.content
    assert not ObservationSpan.all_objects.filter(id=EMAIL).exists()
    span = ObservationSpan.no_workspace_objects.get(id=keyed)
    assert span.tags == ["token-tag", "legacy-tag"]
    for model, rows in ((QueueItem, items), (Score, scores)):
        stored = models.QuerySet(model=model).filter(pk__in=[r.pk for r in rows])
        assert {r.observation_span_id for r in stored} == {keyed}, model
        assert sorted(r.deleted for r in stored) == [False, True], model
    live = Score.objects.get(pk=scores[0].pk)
    assert live.value == {"rating": 1}


@override_settings(ID_TOKEN_SECRET=TEST_ID_TOKEN_SECRET)
def test_backfill_command_migrates_rows_never_replayed(
    monkeypatch, api_client, organization, workspace
):
    """The command moves raw-id rows no replay reaches, keeping their data, and
    a second run changes nothing."""
    project, _client_, _events = _legacy_rows(
        monkeypatch, api_client, organization, workspace
    )
    # A connector-synced row also names its raw id in its upstream link.
    lineage = {"observation_id": EMAIL, "url": f"https://lf.example.test/{EMAIL}"}
    ObservationSpan.no_workspace_objects.filter(id=EMAIL).update(
        tags=["vip"], metadata={"note": "kept", "fi.external.langfuse": lineage}
    )
    keyed = expected_id_token(project, EMAIL)
    command = "backfill_redacted_langfuse_span_ids"

    dry = StringIO()
    call_command(command, "--project-id", str(project.pk), "--dry-run", stdout=dry)
    assert "spans_to_migrate=1" in dry.getvalue()
    assert ObservationSpan.no_workspace_objects.filter(id=EMAIL).exists()

    out = StringIO()
    call_command(command, "--project-id", str(project.pk), stdout=out)

    assert "spans_migrated=1" in out.getvalue()
    assert EMAIL not in out.getvalue()
    assert not ObservationSpan.all_objects.filter(id=EMAIL).exists()
    span = ObservationSpan.no_workspace_objects.get(id=keyed)
    assert span.tags == ["vip"]
    assert span.name == "llm-call"
    assert span.metadata == {
        "note": "kept",
        "fi.external.langfuse.status": "redacted_source_identity",
    }
    child = ObservationSpan.no_workspace_objects.get(id="obs-child")
    assert child.parent_span_id == keyed
    (trace,) = Trace.no_workspace_objects.filter(project=project)
    scores = {s.eval_id: s.observation_span_id for s in _stored_scores([trace])}
    assert scores == {"trace-legacy-score": keyed}

    again = StringIO()
    call_command(command, "--project-id", str(project.pk), stdout=again)
    assert "spans_to_migrate=0" in again.getvalue()
    assert "spans_migrated=0" in again.getvalue()


@override_settings(ID_TOKEN_SECRET="")
def test_backfill_command_needs_the_id_token_secret():
    with pytest.raises(CommandError):
        call_command("backfill_redacted_langfuse_span_ids", "--dry-run")


@pytest.mark.parametrize("redact", [True, False])
@override_settings(ID_TOKEN_SECRET=TEST_ID_TOKEN_SECRET)
def test_a_sent_legacy_obs_id_mark_is_not_kept(monkeypatch, redact):
    """Caller-supplied legacy observation ID marks are stripped before upsert."""
    analyzer = _engines(monkeypatch)
    analyzer.analyze.side_effect = _find_hits
    mark = langfuse_upsert._LEGACY_OBS_IDS
    trace = {"id": "trace-1", mark: {"forged-new": "forged-old"}}

    (stored,) = langfuse_upsert.redact_langfuse_traces([trace], "p", redact=redact)

    assert mark not in stored


@pytest.mark.parametrize("failure_point", ["resolve_project", "upsert_trace"])
def test_database_outage_returns_503_instead_of_207(
    monkeypatch, api_client, organization, workspace, failure_point
):
    """A database outage returns the canonical 503 error envelope, not 207."""
    _engines(monkeypatch)
    _project(organization, workspace, redact=False)
    client = _client(api_client, organization, workspace)
    db_err = OperationalError(f"db unavailable for {EMAIL}")

    target = (
        "_resolve_project"
        if failure_point == "resolve_project"
        else "upsert_langfuse_trace"
    )

    with (
        mock.patch.object(langfuse_ingestion, target, side_effect=db_err),
        capture_logs() as logs,
    ):
        response = _post(client, _trace_events("trace-db-down", "obs-1"))

    assert response.status_code == 503, response.content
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


@override_settings(ID_TOKEN_SECRET="")
def test_plain_repeat_ingestion_clears_previous_end_user_id(
    monkeypatch, api_client, organization, workspace
):
    """Re-ingesting a trace in plain mode with a redacted userId unlinks the
    existing end_user_id on both the observation and the synthetic root span."""
    analyzer = _engines(monkeypatch)
    analyzer.analyze.side_effect = _find_users
    project = _project(organization, workspace, redact=True)
    client = _client(api_client, organization, workspace)
    events = _trace_events("trace-1", "obs-1")
    events[0]["body"]["userId"] = "customer-42"

    first = _post(client, events)
    assert first.status_code == 207, first.content
    expected_user = deterministic_end_user_id(
        str(project.id), organization.id, "customer-42", "custom"
    )
    _traces, seeded_spans = _stored(organization)
    assert {s.id for s in seeded_spans} == {"obs-1", "root-trace-1"}
    assert {str(s.end_user_id) for s in seeded_spans} == {str(expected_user)}

    events[0]["body"]["userId"] = EMAIL
    with (
        mock.patch.object(
            langfuse_upsert, "CuratedEndUser", wraps=CuratedEndUser
        ) as curated,
        capture_logs() as logs,
    ):
        second = _post(client, events)

    assert second.status_code == 207, second.content
    curated.assert_not_called()
    _traces, updated_spans = _stored(organization)
    assert {s.id for s in updated_spans} == {"obs-1", "root-trace-1"}
    assert [s.end_user_id for s in updated_spans] == [None, None]
    obs = next(s for s in updated_spans if s.id == "obs-1")
    assert obs.span_attributes["user.id"] == TOKEN
    assert (
        _end_user_drops(logs)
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
    assert EMAIL not in json.dumps(logs, default=str)


@override_settings(ID_TOKEN_SECRET="")
def test_a_later_observation_batch_keeps_a_dropped_end_user_unlinked(
    monkeypatch, api_client, organization, workspace
):
    """A generation sent after its trace, whose end user redaction dropped,
    stays without an end user."""
    analyzer = _engines(monkeypatch)
    analyzer.analyze.side_effect = _find_users
    _project(organization, workspace, redact=True)
    client = _client(api_client, organization, workspace)
    first = _trace_events("trace-1", "obs-1")
    first[0]["body"]["userId"] = EMAIL
    assert _post(client, first).status_code == 207

    later = _trace_events("trace-1", "obs-2")[1:3]
    response = _post(client, later)

    assert response.status_code == 207, response.content
    _traces, spans = _stored(organization)
    assert {s.id for s in spans} == {"obs-1", "obs-2", "root-trace-1"}
    assert [s.end_user_id for s in spans] == [None] * 3
