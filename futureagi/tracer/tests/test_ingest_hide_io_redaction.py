"""The ``hide_io`` redaction mode on every backend ingest path.

Each path is run in the three states a project can be in: redaction in the
``hide_io`` mode, redaction in the ``mask_pii`` mode, and redaction off. The
scrubber runs over stand-in engines that recognise only emails, so a test can
tell hidden content from masked content and from content kept as sent.
"""

import copy
import json
import re
import uuid
from types import SimpleNamespace
from unittest import mock

import pytest
from django.core.cache import cache
from django.test import override_settings

from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.services.observability_providers import ObservabilityService
from tracer.tests.id_tokens import TEST_ID_TOKEN_SECRET
from tracer.utils import (
    create_otel_span,
    langfuse_upsert,
    pii_scrubber,
    pii_settings,
    trace_ingestion,
)
from tracer.utils import observability_provider as op
from tracer.utils.pii_hide_io import (
    hide_io_in_attributes,
    hide_io_in_call_logs,
    hide_io_in_events,
    hide_io_in_metadata,
    hide_io_in_raw_log,
)
from tracer.utils.pii_scrubber import HIDDEN_IO
from tracer.utils.pii_settings import (
    get_pii_settings_for_projects,
    hides_io,
    invalidate_pii_cache,
    project_ingest_hides_io,
)
from tracer.utils.shared_trace_projection import _HIDDEN_IO

EMAIL = "jane.doe@example.com"
TOKEN = "<EMAIL_ADDRESS>"
PHRASE = "the blue folder"
TEXT = f"{PHRASE} for {EMAIL}"
MASKED = f"{PHRASE} for {TOKEN}"
CALL_ID = "123e4567-e89b-42d3-a456-426614174000"
MODES = ("hide_io", "mask_pii", None)
_EMAIL_PATTERN = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def _scrub(text, *, strict=False):
    return _EMAIL_PATTERN.sub(TOKEN, text)


def _find(*, text, **_kwargs):
    return [
        SimpleNamespace(
            entity_type="EMAIL_ADDRESS", start=hit.start(), end=hit.end(), score=1
        )
        for hit in _EMAIL_PATTERN.finditer(text)
    ]


@pytest.fixture(autouse=True)
def scans():
    """Ready stand-in engines and an empty settings cache. Yields the scrubber's
    text scan, whose calls show what was scanned."""
    analyzer = mock.Mock()
    analyzer.analyze = mock.Mock(side_effect=_find)
    cache.clear()
    with (
        override_settings(ID_TOKEN_SECRET=TEST_ID_TOKEN_SECRET),
        mock.patch.object(pii_scrubber, "_ensure_engines", return_value=True),
        mock.patch.object(pii_scrubber, "_analyzer", analyzer),
        mock.patch.object(
            pii_scrubber, "scrub_pii_in_string", side_effect=_scrub
        ) as scan,
    ):
        yield scan
    cache.clear()


def _metadata(mode):
    if mode is None:
        # The mode of a project whose redaction is off does not count.
        return {"pii_redaction_enabled": False, "pii_redaction_mode": "hide_io"}
    return {"pii_redaction_enabled": True, "pii_redaction_mode": mode}


def _project(organization, workspace, mode, **fields):
    values = {"name": f"hide-io-{uuid.uuid4().hex[:8]}", "trace_type": "observe"}
    return Project.objects.create(
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        metadata=_metadata(mode),
        **{**values, **fields},
    )


def _expected(mode, sent=TEXT):
    """What a content column that was sent *sent* holds."""
    return {"hide_io": HIDDEN_IO, "mask_pii": _scrub(sent), None: sent}[mode]


def _assert_content(mode, stored):
    text = json.dumps(stored, default=str)
    assert (PHRASE in text) is (mode != "hide_io")
    assert (EMAIL in text) is (mode is None)
    assert (HIDDEN_IO in text) is (mode == "hide_io")


# ---------------------------------------------------------------------------
# The rules for attribute names
# ---------------------------------------------------------------------------


def test_the_marker_is_the_one_shared_traces_show():
    assert HIDDEN_IO == _HIDDEN_IO


@pytest.mark.parametrize(
    "key,value",
    [
        ("input.value", TEXT),
        ("output.value", {"answer": TEXT}),
        ("fi.llm.input", [{"role": "user", "content": TEXT}]),
        ("raw.output", json.dumps({"text": TEXT})),
        ("query", TEXT),
        ("response", TEXT),
        ("gen_ai.input.messages", [{"role": "user", "content": TEXT}]),
        ("gen_ai.input.messages.0.message.content", TEXT),
        ("gen_ai.system_instructions", TEXT),
        ("gen_ai.tool.call.arguments", {"path": TEXT}),
        ("gen_ai.tool.call.result", TEXT),
        ("gen_ai.tool.definitions", [{"name": "search"}]),
        ("llm.output_messages.0.message.tool_calls.0.function.arguments", TEXT),
        ("llm.prompts", [TEXT]),
        ("gen_ai.completion", TEXT),
        ("conversation.transcript.0.message.content", TEXT),
        ("provider_transcript", TEXT),
        ("inputText", TEXT),
        ("traceloop.entity.input", 7),
        ("langfuse.observation.output", TEXT),
        ("langfuse.observation.status_message", TEXT),
        ("metadata", TEXT),
        ("metadata.plan", TEXT),
        # Text this long is content even under the name of an id.
        ("message.id", "x" * 300),
    ],
)
def test_content_is_hidden_whatever_its_type(key, value):
    assert hide_io_in_attributes({key: value}) == {key: HIDDEN_IO}


@pytest.mark.parametrize(
    "key,value",
    [
        ("fi.span.kind", "LLM"),
        ("gen_ai.input.messages.0.message.role", "user"),
        ("gen_ai.request.model", "gpt-4o"),
        ("gen_ai.response.model", "gpt-4o"),
        ("gen_ai.provider.name", "openai"),
        ("gen_ai.operation.name", "chat"),
        ("gen_ai.tool.name", "search"),
        ("gen_ai.tool.call.id", "call_1"),
        ("llm.token_count.prompt", 12),
        ("llm.token_count.completion", "7"),
        ("gen_ai.usage.input_tokens", 12),
        ("gen_ai.usage.output_tokens", 7),
        ("gen_ai.usage.prompt_tokens_details", {"cached_tokens": 3}),
        ("langfuse.observation.usage_details", '{"input": 12, "output": 7}'),
        ("gen_ai.cost.total", 0.25),
        ("call.duration", 42),
        ("tag.tags", ["beta"]),
        ("session.id", "session-1"),
        ("user.id", "customer-42"),
        ("fi.prompt.template.version", "3"),
        ("fi.simulator.call_execution_id", CALL_ID),
        ("metadata.tenant_id", "t-1"),
        ("metadata.attempt", 2),
        ("input.value", ""),
        ("output.value", None),
    ],
)
def test_names_ids_counts_and_empty_values_are_kept(key, value):
    assert hide_io_in_attributes({key: value}) == {key: value}


def test_content_nested_in_another_attribute_is_hidden():
    attributes = {
        "app": {"turn": {"prompt": TEXT, "id": "t-1", "count": 3}},
        "app.json": json.dumps({"steps": [{"answer": TEXT, "kind": "final"}]}),
        "app.cut": '{"prompt": "the blue fol',
        "app.repeated": '{"prompt": "the blue folder", "prompt": ""}',
        "app.label": "beta",
    }
    sent = copy.deepcopy(attributes)

    hidden = hide_io_in_attributes(attributes)

    assert hidden["app"] == {"turn": {"prompt": HIDDEN_IO, "id": "t-1", "count": 3}}
    assert json.loads(hidden["app.json"]) == {
        "steps": [{"answer": HIDDEN_IO, "kind": "final"}]
    }
    assert hidden["app.cut"] == HIDDEN_IO
    assert PHRASE not in hidden["app.repeated"]
    assert hidden["app.label"] == "beta"
    assert attributes == sent
    # Conversion's result is hidden again, which must change nothing.
    assert hide_io_in_attributes(hidden) == hidden


def test_a_count_keeps_only_its_numbers():
    details = {"cached_tokens": 3, "note": TEXT}

    hidden = hide_io_in_attributes({"gen_ai.usage.prompt_tokens_details": details})

    assert hidden == {
        "gen_ai.usage.prompt_tokens_details": {"cached_tokens": 3, "note": HIDDEN_IO}
    }


@pytest.mark.parametrize("encode", [lambda value: value, json.dumps])
def test_metadata_keeps_its_names_and_its_call_link(encode):
    metadata = {
        "plan": TEXT,
        "attempt": 2,
        "call_execution_id": CALL_ID,
        "fi": {"simulator": {"call_execution_id": CALL_ID, "note": TEXT}, "x": TEXT},
    }

    hidden = hide_io_in_metadata(encode(metadata))

    assert hidden == encode(
        {
            "plan": HIDDEN_IO,
            "attempt": HIDDEN_IO,
            "call_execution_id": CALL_ID,
            "fi": {
                "simulator": {"call_execution_id": CALL_ID, "note": HIDDEN_IO},
                "x": HIDDEN_IO,
            },
        }
    )


def test_event_text_is_hidden_and_its_structure_kept():
    events = [
        {
            "name": "exception",
            "timestamp": "2026-01-01T00:00:00Z",
            "dropped_attributes_count": 0,
            "attributes": {
                "exception.type": "ValueError",
                "exception.message": TEXT,
                "exception.stacktrace": TEXT,
                "note": TEXT,
                "attempt": 2,
            },
        },
        TEXT,
    ]

    assert hide_io_in_events(events) == [
        {
            "name": "exception",
            "timestamp": "2026-01-01T00:00:00Z",
            "dropped_attributes_count": 0,
            "attributes": {
                "exception.type": "ValueError",
                "exception.message": HIDDEN_IO,
                "exception.stacktrace": HIDDEN_IO,
                "note": HIDDEN_IO,
                "attempt": 2,
            },
        },
        HIDDEN_IO,
    ]


def test_a_call_log_keeps_its_time_level_and_category():
    entry = {
        "id": "1",
        "logged_at": "2026-01-01T00:00:00Z",
        "level": "info",
        "category": "model",
        "body": TEXT,
        "attributes": {"note": TEXT},
        "payload": {"level": "info", "body": TEXT, "note": TEXT},
    }

    assert hide_io_in_call_logs([entry]) == [
        {
            "id": "1",
            "logged_at": "2026-01-01T00:00:00Z",
            "level": "info",
            "category": "model",
            "body": HIDDEN_IO,
            "attributes": {},
            "payload": {"level": "info", "body": HIDDEN_IO},
        }
    ]


# ---------------------------------------------------------------------------
# Which projects use the mode
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("mode", MODES)
def test_the_mode_is_read_with_the_setting(organization, workspace, mode):
    project = _project(organization, workspace, mode)
    batch = {(project.name, "observe")}
    org_id = str(organization.id)

    for _ in range(2):  # from the database, then from the cache
        settings = get_pii_settings_for_projects(batch, org_id, workspace.id)
        assert settings == {project.name: mode is not None}
        assert hides_io(settings, project.name) is (mode == "hide_io")
    assert project_ingest_hides_io(project) is (mode == "hide_io")


@pytest.mark.django_db
def test_a_name_hides_when_any_redacting_project_with_it_does(organization, workspace):
    masks = _project(organization, workspace, "mask_pii", name="support")
    _project(
        organization, workspace, "hide_io", name="support", trace_type="experiment"
    )

    assert project_ingest_hides_io(masks) is True


@pytest.mark.django_db
def test_a_cached_setting_without_a_mode_is_read_again(organization, workspace):
    """An older worker caches only whether a name is redacted."""
    project = _project(organization, workspace, "hide_io")
    org_id = str(organization.id)
    key = pii_settings._cache_key(org_id, str(workspace.id), project.name)
    cache.set(key, True, 300)

    settings = get_pii_settings_for_projects(
        {(project.name, "observe")}, org_id, workspace.id
    )

    assert hides_io(settings, project.name) is True
    assert cache.get(key) is True


@pytest.mark.django_db
def test_a_change_of_mode_is_seen_once_the_entry_is_cleared(organization, workspace):
    project = _project(organization, workspace, "mask_pii")
    batch = {(project.name, "observe")}
    org_id = str(organization.id)
    first = get_pii_settings_for_projects(batch, org_id, workspace.id)
    assert hides_io(first, project.name) is False
    project.metadata = _metadata("hide_io")
    project.save(update_fields=["metadata"])

    invalidate_pii_cache(org_id, project.name, workspace.id)

    settings = get_pii_settings_for_projects(batch, org_id, workspace.id)
    assert hides_io(settings, project.name) is True


def test_a_mode_that_cannot_be_read_leaves_the_name_masked():
    with mock.patch.object(pii_settings, "_lookup", side_effect=RuntimeError("down")):
        settings = get_pii_settings_for_projects({("support", "observe")}, "org1")

    assert settings == {"support": True}
    assert hides_io(settings, "support") is False


# ---------------------------------------------------------------------------
# OTLP: the batch task (HTTP and gRPC) and the single-span endpoint
# ---------------------------------------------------------------------------


def _otel_span(project):
    resource = {
        "project_name": project.name,
        "project_type": "observe",
        "service.name": "svc",
    }
    return {
        "resource": {"attributes": resource},
        "scope": {},
        "trace_id": uuid.uuid4().hex,
        "span_id": "00f067aa0ba902b7",
        "name": "chat",
        "start_time": 1_700_000_000_000_000_000,
        "end_time": 1_700_000_001_000_000_000,
        "attributes": {
            "fi.span.kind": "LLM",
            "input.value": TEXT,
            "output.value": TEXT,
            "llm.model_name": "gpt-4o",
            "llm.system": "openai",
            "llm.token_count.prompt": 12,
            "llm.token_count.completion": 7,
            "llm.token_count.total": 19,
            "gen_ai.request.parameters": json.dumps({"stop": TEXT}),
            "tag.tags": ["beta"],
            "session.id": "session-1",
            "app": {"turn": {"prompt": TEXT}},
        },
        "events": [
            {
                "name": "gen_ai.choice",
                "dropped_attributes_count": 0,
                "attributes": {"note": TEXT},
                "timestamp": None,
            }
        ],
        "links": [
            {
                "trace_id": uuid.uuid4().hex,
                "span_id": uuid.uuid4().hex[:16],
                "attributes": {"fi.agent.turn.id": json.dumps({"query": TEXT})},
                "dropped_attributes_count": 0,
            }
        ],
        "dropped_events_count": 0,
        "dropped_links_count": 0,
        "status": "ERROR",
        "status_message": TEXT,
        "parent_id": None,
        "project_name": project.name,
        "project_type": "observe",
        "project_version_name": None,
        "project_version_id": None,
        "latency": 1000,
        "eval_tags": None,
        "metadata": {"plan": TEXT, "call_execution_id": CALL_ID},
        "session_name": None,
    }


class _Stopped(Exception):
    """Raised in place of the batch task's first write."""


def _batch(span, organization, workspace):
    captured = []

    def stop(parsed_data_list):
        captured.extend(parsed_data_list)
        raise _Stopped

    storage = trace_ingestion.payload_storage
    with (
        mock.patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=True),
        mock.patch.object(storage, "retrieve", return_value=b"x"),
        mock.patch.object(trace_ingestion, "deserialize_trace_payload"),
        mock.patch.object(trace_ingestion, "_parse_otel_request", return_value=[span]),
        mock.patch.object(trace_ingestion, "_fetch_or_create_traces", side_effect=stop),
        pytest.raises(_Stopped),
    ):
        trace_ingestion.bulk_create_observation_span_task._original_func(
            "payload:in", str(organization.id), None, str(workspace.id), "protobuf"
        )
    return captured[0]


def _single(span, organization, workspace):
    return create_otel_span.prepare_otel_span(
        span, str(organization.id), None, str(workspace.id)
    )


@pytest.mark.django_db
@pytest.mark.parametrize("convert", [_batch, _single])
@pytest.mark.parametrize("mode", MODES)
def test_an_otlp_span(organization, workspace, scans, convert, mode):
    project = _project(organization, workspace, mode)

    row = convert(_otel_span(project), organization, workspace)["observation_span"]

    _assert_content(mode, row)
    for field in ("input", "output", "status_message"):
        assert row[field] == _expected(mode)
    assert row["metadata"] == {"plan": _expected(mode), "call_execution_id": CALL_ID}
    assert row["model_parameters"] == {"stop": _expected(mode)}
    (event,) = row["span_events"]
    assert event["name"] == "gen_ai.choice"
    assert event["attributes"] == {"note": _expected(mode)}
    (link,) = row["span_attributes"]["fi.otel.links"]
    assert link["attributes"] == {"fi.agent.turn.id": {"query": _expected(mode)}}
    assert row["span_attributes"]["app"] == {"turn": {"prompt": _expected(mode)}}
    assert row["span_attributes"]["input.value"] == _expected(mode)
    # What lists, filters and charts read is the same in every mode.
    assert row["name"] == "chat"
    assert row["model"] == "gpt-4o"
    assert row["provider"] == "openai"
    assert row["status"] == "ERROR"
    assert row["tags"] == ["beta"]
    assert row["id"] == "00f067aa0ba902b7"
    assert row["prompt_tokens"] == 12
    assert row["completion_tokens"] == 7
    assert row["total_tokens"] == 19
    assert row["latency_ms"] == 1000
    assert row["span_attributes"]["session.id"] == "session-1"
    if mode == "hide_io":
        assert HIDDEN_IO not in {call.args[0] for call in scans.call_args_list}


@pytest.mark.django_db
def test_only_the_spans_of_a_hiding_project_are_hidden(organization, workspace):
    hides = _project(organization, workspace, "hide_io")
    masks = _project(organization, workspace, "mask_pii")
    spans = [_otel_span(hides), _otel_span(masks)]

    create_otel_span.scrub_pii_in_otel_spans(spans, organization.id, workspace.id)

    assert [span["attributes"]["input.value"] for span in spans] == [HIDDEN_IO, MASKED]


# ---------------------------------------------------------------------------
# REST: span and trace rows
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("mode", MODES)
def test_a_span_row(organization, workspace, mode):
    project = _project(organization, workspace, mode)
    row = {
        "project": project,
        "id": "00f067aa0ba902b7",
        "name": "chat",
        "observation_type": "llm",
        "status": "OK",
        "model": "gpt-4o",
        "prompt_tokens": 12,
        "cost": 0.25,
        "tags": ["beta"],
        "input": {"question": TEXT},
        "output": TEXT,
        "status_message": TEXT,
        "metadata": {"plan": TEXT},
        "model_parameters": {"stop": TEXT},
        "eval_input": [TEXT],
        "span_attributes": {"input.value": TEXT, "llm.model_name": "gpt-4o"},
        "eval_attributes": {"output.value": TEXT},
        "resource_attributes": {"user.query": TEXT, "service.name": "svc"},
        "span_events": [{"name": "gen_ai.choice", "attributes": {"note": TEXT}}],
    }

    create_otel_span.scrub_pii_in_span_rows([row])

    _assert_content(mode, row)
    value = _expected(mode)
    hidden = mode == "hide_io"
    assert row["input"] == (HIDDEN_IO if hidden else {"question": value})
    assert row["eval_input"] == ([] if hidden else [value])
    assert row["output"] == row["status_message"] == value
    assert row["metadata"] == {"plan": value}
    assert row["model_parameters"] == {"stop": value}
    assert row["span_attributes"] == {"input.value": value, "llm.model_name": "gpt-4o"}
    assert row["eval_attributes"] == {"output.value": value}
    assert row["resource_attributes"] == {"user.query": value, "service.name": "svc"}
    assert row["span_events"] == [
        {"name": "gen_ai.choice", "attributes": {"note": value}}
    ]
    assert row["id"] == "00f067aa0ba902b7"
    assert (row["name"], row["model"], row["status"]) == ("chat", "gpt-4o", "OK")
    assert (row["prompt_tokens"], row["cost"], row["tags"]) == (12, 0.25, ["beta"])


@pytest.mark.django_db
@pytest.mark.parametrize("mode", MODES)
def test_a_trace_row(organization, workspace, mode):
    project = _project(organization, workspace, mode)
    row = {
        "project": project,
        "name": "chat",
        "tags": ["beta"],
        "input": TEXT,
        "output": TEXT,
        "error": TEXT,
        "metadata": {"plan": TEXT, "call_execution_id": CALL_ID},
    }

    create_otel_span.scrub_pii_in_trace_rows([row])

    _assert_content(mode, row)
    value = _expected(mode)
    assert row["input"] == row["output"] == row["error"] == value
    assert row["metadata"] == {"plan": value, "call_execution_id": CALL_ID}
    assert (row["name"], row["tags"]) == ("chat", ["beta"])


# ---------------------------------------------------------------------------
# Langfuse: the ingestion endpoint and the scheduled import
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("mode", MODES)
def test_a_langfuse_trace(organization, workspace, mode):
    project = _project(organization, workspace, mode)
    trace = {
        "id": "trace-1",
        "name": "chat",
        "tags": ["beta"],
        "input": {"question": TEXT},
        "output": TEXT,
        "metadata": {"plan": TEXT, "call_execution_id": CALL_ID},
        "sessionId": "session-1",
        "observations": [
            {
                "id": "obs-1",
                "name": "llm-call",
                "model": "gpt-4o",
                "input": [{"role": "user", "content": TEXT}],
                "output": TEXT,
                "metadata": {"plan": TEXT},
                "modelParameters": {"stop": TEXT},
                "usageDetails": {"input": 12, "output": 7},
            }
        ],
        "scores": [{"name": "quality", "value": 0.9, "comment": TEXT}],
    }

    (stored,) = langfuse_upsert.redact_langfuse_traces(
        [trace],
        project.pk,
        redact=langfuse_upsert.langfuse_pii_redaction_enabled(project),
    )

    _assert_content(mode, stored)
    value = _expected(mode)
    assert stored["output"] == value
    assert stored["metadata"] == {"plan": value, "call_execution_id": CALL_ID}
    assert (stored["name"], stored["tags"]) == ("chat", ["beta"])
    assert stored["sessionId"] == "session-1"
    (observation,) = stored["observations"]
    assert observation["output"] == value
    assert observation["metadata"] == {"plan": value}
    assert observation["modelParameters"] == {"stop": value}
    assert observation["id"] == "obs-1"
    assert observation["model"] == "gpt-4o"
    assert observation["usageDetails"] == {"input": 12, "output": 7}
    if mode == "hide_io":
        assert stored["input"] == observation["input"] == HIDDEN_IO
    assert stored["scores"] == [{"name": "quality", "value": 0.9, "comment": value}]


# ---------------------------------------------------------------------------
# Voice provider pulls
# ---------------------------------------------------------------------------

NUMBER = "+14155550123"
RECORDING = "https://storage.example/mono.wav"


def _vapi_log():
    return {
        "id": "call-1",
        "assistantId": "assistant-1",
        "type": "inboundPhoneCall",
        "status": "ended",
        "endedReason": "customer-ended-call",
        "startedAt": "2026-01-01T10:00:01+00:00",
        "endedAt": "2026-01-01T10:01:01+00:00",
        "cost": 0.12,
        "costBreakdown": {"total": 0.12, "llm": 0.05},
        "customer": {"number": NUMBER, "name": PHRASE},
        "transcript": TEXT,
        "analysis": {"summary": TEXT, "structuredData": {"reason": TEXT}},
        "messages": [{"role": "user", "message": TEXT}],
        "artifact": {
            "recordingUrl": RECORDING,
            "recording": {"mono": {"combinedUrl": RECORDING}},
        },
    }


@pytest.mark.parametrize("hide_io", [True, False])
def test_a_pulled_call(hide_io):
    call = {
        "id": "call-1",
        "input": TEXT,
        "output": TEXT,
        "cost": 0.12,
        "span_attributes": {
            "raw_log": _vapi_log(),
            "provider_transcript": TEXT,
            "conversation.transcript.0.message.role": "user",
            "conversation.transcript.0.message.content": TEXT,
            "call.status": "ended",
            "call.duration": 60,
        },
    }

    op._scrub_pulled_call(call, "vapi", hide_io=hide_io)

    mode = "hide_io" if hide_io else "mask_pii"
    _assert_content(mode, call)
    attributes = call["span_attributes"]
    assert call["input"] == call["output"] == _expected(mode)
    assert attributes["provider_transcript"] == _expected(mode)
    assert attributes["conversation.transcript.0.message.role"] == "user"
    assert (attributes["call.status"], attributes["call.duration"]) == ("ended", 60)
    raw_log = attributes["raw_log"]
    assert (raw_log["id"], raw_log["status"]) == ("call-1", "ended")
    assert raw_log["costBreakdown"] == {"total": 0.12, "llm": 0.05}
    assert raw_log["customer"]["number"] == "<PHONE_NUMBER>"
    assert NUMBER not in json.dumps(call)
    assert (RECORDING in json.dumps(raw_log)) is not hide_io


def test_a_hidden_raw_log_keeps_the_types_its_readers_walk():
    """The call list and detail read the stored payload field by field."""
    raw_log = hide_io_in_raw_log(_vapi_log(), op._raw_log_paths_kept_hidden("vapi"))

    assert raw_log["messages"] == []
    assert raw_log["analysis"] == {}
    assert raw_log["artifact"] == {"recordingUrl": None, "recording": {}}
    assert raw_log["transcript"] == HIDDEN_IO
    processed = ObservabilityService.process_raw_logs(raw_log, "vapi")
    assert processed["transcript"] == []
    assert processed["duration_seconds"] == 60
