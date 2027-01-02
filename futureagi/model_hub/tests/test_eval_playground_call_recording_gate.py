"""What the eval playground hands the judge from a simulation call.

The recording is offered only where the run's environment keeps one, and the
call's metadata is reduced to an allow-list on every run. A call is named by
``call_id`` or by the ``id`` of the ``call_context`` sent (the call detail a
composite run sends whole), and a named call's context is always the one the
server builds; an id that names no call in the caller's scope is refused.
Where the environment keeps no recordings, a run whose final judge inputs
hold any recording of the named call, re-encoded spellings included, is
refused: the request's own values and the span, trace and session contexts
the server builds from ids alike, on the single playground and both
composite routes.
"""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import quote

import pytest

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import DatasetSourceChoices, OwnerChoices
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import CompositeEvalChild, EvalTemplate
from model_hub.utils.composite_execution import CompositeRunOutcome
from model_hub.views import separate_evals as playground
from simulate.models.agent_definition import AgentDefinition
from simulate.models.run_test import RunTest
from simulate.models.scenarios import Scenarios
from simulate.models.test_execution import CallExecution
from simulate.models.test_execution import TestExecution as SimTestExecution
from simulate.services.call_metadata_prompts import deduplicate_call_metadata_prompts
from tracer.models.project import Project

pytestmark = pytest.mark.django_db

NO_RECORDING_LEVELS = ("metadata-only", "traces")
RECORDING_LEVELS = ("traces-and-recordings", "full")
COMPOSITE_ROUTES = ("saved", "adhoc")

RECORDING_URL = "https://recordings.example.test/call-combined.wav"
STEREO_URL = "https://recordings.example.test/call-stereo.wav"
# Recording URLs held in the call's provider data.
PROVIDER_RECORDING_URLS = (
    "https://recordings.example.test/provider-combined.wav",
    "https://recordings.example.test/provider-artifact-mono.wav",
)
# Recording URLs held in the call's metadata, under recording-source keys.
METADATA_RECORDING_URLS = (
    "https://recordings.example.test/hosted-assistant.wav",
    "https://recordings.example.test/alk-combined.wav",
    "https://recordings.example.test/provider-stereo.wav",
    "https://recordings.example.test/metadata-stereo.wav",
)
ALL_RECORDING_URLS = (
    RECORDING_URL,
    STEREO_URL,
    *PROVIDER_RECORDING_URLS,
    *METADATA_RECORDING_URLS,
)
TOKEN_VALUES = ("planted-api-secret-value", "planted-api-key-value")
KEPT_METADATA = {
    "agent_description": "Books tables for a restaurant",
    "language": "en",
    "initial_message": "Hello, I would like a table",
}
# Spellings of RECORDING_URL that are the same recording.
RECORDING_URL_VARIANTS = {
    "percent-encoded": quote(RECORDING_URL, safe=""),
    "double-encoded": quote(quote(RECORDING_URL, safe=""), safe=""),
    "json-escaped": RECORDING_URL.replace("/", "\\/"),
    "unicode-escaped": RECORDING_URL.replace("/", "\\u002F"),
    "upper-cased": RECORDING_URL.upper(),
    "other-scheme": RECORDING_URL.replace("https://", "http://"),
    "re-signed": f"{RECORDING_URL}?X-Amz-Signature=0123abcd&X-Amz-Expires=60",
    "path-encoded": RECORDING_URL.replace("call-combined", "call%2Dcombined"),
}
VARIANTS = list(RECORDING_URL_VARIANTS.values())
VARIANT_IDS = list(RECORDING_URL_VARIANTS)


def _call_metadata():
    hosted, alk, provider, stereo = METADATA_RECORDING_URLS
    secret, key = TOKEN_VALUES
    return {
        **KEPT_METADATA,
        "hosted_harness_artifacts": {"recording_assistant": {"url": hosted}},
        "alk_recording_artifacts": {"recording_combined": {"url": alk}},
        "vapi": {"recording": {"stereo": provider}},
        "stereo_recording_url": stereo,
        "customer_livekit_api_secret": secret,
        "user_api_key": key,
        "system_prompt": "Simulator instructions",
        "harness_outcome_status": "completed",
    }


def _provider_call_data():
    combined, mono = PROVIDER_RECORDING_URLS
    return {
        "vapi": {
            "recording": {"combined": combined},
            "artifact": {"recording": {"mono": {"combinedUrl": mono}}},
            "endedReason": "customer-ended-call",
            # A URL that is not a recording is not gathered.
            "webCallUrl": "https://provider.example.test/web-call",
        }
    }


def _create_call(organization, workspace):
    agent = AgentDefinition.objects.create(
        agent_name=f"Playground Agent {uuid.uuid4().hex[:8]}",
        inbound=True,
        description="Playground recording gate agent",
        organization=organization,
        workspace=workspace,
    )
    run_test = RunTest.objects.create(
        name=f"Playground Run {uuid.uuid4().hex[:8]}",
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
    )
    test_execution = SimTestExecution.objects.create(
        run_test=run_test,
        agent_definition=agent,
        status=SimTestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        completed_calls=1,
    )
    dataset = Dataset.objects.create(
        name=f"Playground Dataset {uuid.uuid4().hex[:8]}",
        source=DatasetSourceChoices.SCENARIO.value,
        organization=organization,
        workspace=workspace,
    )
    scenario = Scenarios.objects.create(
        name="Table booking scenario",
        source="Playground scenario",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        agent_definition=agent,
    )
    return CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        duration_seconds=42,
        recording_url=RECORDING_URL,
        stereo_recording_url=STEREO_URL,
        provider_call_data=_provider_call_data(),
        call_metadata=_call_metadata(),
    )


@pytest.fixture
def call_execution(organization, workspace):
    return _create_call(organization, workspace)


@pytest.fixture
def other_org_call(user):
    suffix = uuid.uuid4().hex[:8]
    other_org = Organization.objects.create(name=f"Other Org {suffix}")
    other_workspace = Workspace.objects.create(
        name=f"Other Workspace {suffix}",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    return _create_call(other_org, other_workspace)


def _call_detail(call, call_id=None):
    """The call detail the call page sends whole as call_context."""
    return {
        "id": str(call.id) if call_id is None else call_id,
        "test_execution_id": str(call.test_execution_id),
        "audio_url": RECORDING_URL,
        "recordings": {"combined": RECORDING_URL, "stereo": STEREO_URL},
        "provider_call_data": _provider_call_data(),
        "call_metadata": _call_metadata(),
        "transcript": [{"role": "user", "content": "A table for two"}],
    }


@pytest.fixture
def playground_post(auth_client, monkeypatch):
    """Post to the playground for a call; returns the response and the judge."""
    template = SimpleNamespace(config={}, model=None)
    monkeypatch.setattr(
        playground, "_get_accessible_eval_template", lambda *a, **k: template
    )
    monkeypatch.setattr("tfc.ee_gates.turing_oss_gate_for_template", lambda *_: None)
    run_eval = Mock(
        return_value={
            "output": "Passed",
            "reason": "model-free capture",
            "model": "",
            "metadata": {},
            "output_type": "Pass/Fail",
            "log_id": None,
        }
    )
    monkeypatch.setattr(playground, "run_eval_func", run_eval)
    template_id = str(uuid.uuid4())

    def post(call, **extra):
        run_eval.reset_mock()
        body = {
            "template_id": template_id,
            "call_id": str(call.id),
            "run_test_id": str(call.test_execution.run_test_id),
            "model": "",
            "config": {"data_injection": {"call_context": True}},
        }
        body.update(extra)
        response = auth_client.post("/model-hub/eval-playground/", body, format="json")
        return response, run_eval

    return post


@pytest.fixture
def preview(playground_post):
    def post(call, **extra):
        response, run_eval = playground_post(call, **extra)
        assert response.status_code == 200, response.data
        run_eval.assert_called_once()
        return run_eval.call_args, run_eval.call_args.kwargs["call_context"]

    return post


@pytest.fixture
def artifact_level(monkeypatch):
    """Stand in for the run test's environment at the given artifact level."""
    asked = []

    def at(level):
        def lookup(run_test_id):
            asked.append(run_test_id)
            return level

        monkeypatch.setattr(
            "simulate.services.harness_evals.harness_artifact_level", lookup
        )
        return asked

    return at


def _assert_refused(response, judge, level):
    assert response.status_code == 400, response.data
    judge.assert_not_called()
    message = str(response.data)
    assert "artifact level" in message
    assert level in message


def _assert_unavailable(response, judge):
    assert response.status_code == 400, response.data
    judge.assert_not_called()
    assert "selected simulation call is unavailable" in str(response.data)


def _assert_server_context(context, call, keeps_recording):
    assert context["id"] == str(call.id)
    assert context["call_metadata"] == KEPT_METADATA
    assert "provider_call_data" not in context
    assert "recordings" not in context
    assert "audio_url" not in context
    if keeps_recording:
        assert context["recording_url"] == RECORDING_URL
    else:
        assert "recording_url" not in context


def _assert_nothing_held_back_is_sent(sent, recordings=True):
    if recordings:
        for url in ALL_RECORDING_URLS:
            assert url not in sent
    for value in TOKEN_VALUES:
        assert value not in sent
    assert "Simulator instructions" not in sent


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_an_environment_that_keeps_no_recordings_gets_no_recording(
    preview, call_execution, artifact_level, level
):
    asked = artifact_level(level)

    call_args, context = preview(call_execution)

    assert asked == [call_execution.test_execution.run_test_id]
    assert "recording_url" not in context
    sent = str(call_args)
    for url in ALL_RECORDING_URLS:
        assert url not in sent


@pytest.mark.parametrize("level", RECORDING_LEVELS)
def test_an_environment_that_keeps_recordings_gets_the_recording(
    preview, call_execution, artifact_level, level
):
    artifact_level(level)

    _, context = preview(call_execution)

    assert context["recording_url"] == RECORDING_URL


def test_a_run_no_environment_owns_gets_the_recording(preview, call_execution):
    # No harness job on this run test: the real lookup gives None, read as kept.
    _, context = preview(call_execution)

    assert context["recording_url"] == RECORDING_URL


@pytest.mark.parametrize("level", [None, *RECORDING_LEVELS, *NO_RECORDING_LEVELS])
def test_call_metadata_holds_only_allow_listed_keys(
    preview, call_execution, artifact_level, level
):
    if level is not None:
        artifact_level(level)

    call_args, context = preview(call_execution)

    assert set(playground.PLAYGROUND_CALL_METADATA_KEYS) == set(KEPT_METADATA)
    assert context["call_metadata"] == KEPT_METADATA
    sent = str(call_args)
    for url in METADATA_RECORDING_URLS:
        assert url not in sent
    for value in TOKEN_VALUES:
        assert value not in sent
    assert "Simulator instructions" not in sent


def test_call_metadata_allow_list_ignores_a_non_dict():
    assert playground.playground_call_metadata(None) == {}
    assert playground.playground_call_metadata(["agent_description"]) == {}


def test_a_large_runs_call_carries_the_agent_description(preview, call_execution):
    # A run of 20 or more calls stores its repeated prompts once on the run.
    execution = call_execution.test_execution
    assert deduplicate_call_metadata_prompts(
        execution, [call_execution], total_expected_calls=20
    )
    execution.save(update_fields=["execution_metadata"])
    call_execution.save(update_fields=["call_metadata"])
    call_execution.refresh_from_db()
    assert "agent_description" not in call_execution.call_metadata

    call_args, context = preview(call_execution)

    assert context["call_metadata"] == KEPT_METADATA
    # The simulator's own prompt moved with it and stays out of the eval.
    sent = str(call_args)
    assert "Simulator instructions" not in sent
    assert "prompt_refs" not in sent


def test_an_agent_description_the_run_no_longer_holds_is_left_out(
    preview, call_execution
):
    metadata = {**call_execution.call_metadata, "prompt_refs": {}}
    metadata["prompt_refs"]["agent_description"] = "0123456789abcdef"
    del metadata["agent_description"]
    call_execution.call_metadata = metadata
    call_execution.save(update_fields=["call_metadata"])

    _, context = preview(call_execution)

    assert "agent_description" not in context["call_metadata"]


# --- Recordings carried in the request's own inputs ---------------------------


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
@pytest.mark.parametrize("url", ALL_RECORDING_URLS)
@pytest.mark.parametrize("shape", ["equal", "within"])
def test_a_mapping_value_holding_a_recording_is_refused(
    playground_post, call_execution, artifact_level, level, url, shape
):
    artifact_level(level)
    value = url if shape == "equal" else f"Recording: {url} (combined)"

    response, run_eval = playground_post(call_execution, mapping={"input_audio": value})

    _assert_refused(response, run_eval, level)


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
@pytest.mark.parametrize("variant", VARIANTS, ids=VARIANT_IDS)
def test_a_re_encoded_recording_in_the_mapping_is_refused(
    playground_post, call_execution, artifact_level, level, variant
):
    artifact_level(level)

    response, run_eval = playground_post(
        call_execution, mapping={"input_audio": f"Recording: {variant}"}
    )

    _assert_refused(response, run_eval, level)


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
@pytest.mark.parametrize(
    "extra",
    [
        # The simulation test mode sends its mapping inside config.
        {
            "config": {
                "data_injection": {"call_context": True},
                "mapping": {"conversation": RECORDING_URL},
            }
        },
        # The call detail names the combined recording audio_url.
        {"mapping": {"audio_url": RECORDING_URL}},
        {"mapping": {"stereo": STEREO_URL}},
        {"mapping": {"tracks": [{"url": PROVIDER_RECORDING_URLS[1]}]}},
        {"params": {"reference": METADATA_RECORDING_URLS[0]}},
        {"row_context": {"audio": METADATA_RECORDING_URLS[1]}},
        {"span_context": {METADATA_RECORDING_URLS[2]: "audio"}},
        {"input_data_types": {METADATA_RECORDING_URLS[3]: "audio"}},
    ],
    ids=[
        "config-mapping",
        "audio-url-key",
        "stereo",
        "nested-provider",
        "params",
        "row-context",
        "context-key",
        "input-data-types",
    ],
)
def test_a_recording_anywhere_in_the_request_inputs_is_refused(
    playground_post, call_execution, artifact_level, level, extra
):
    artifact_level(level)

    response, run_eval = playground_post(call_execution, **extra)

    _assert_refused(response, run_eval, level)


@pytest.mark.parametrize("level", [None, *RECORDING_LEVELS])
def test_a_mapping_value_holding_a_recording_is_allowed_where_recordings_are_kept(
    preview, call_execution, artifact_level, level
):
    if level is not None:
        artifact_level(level)

    call_args, _ = preview(call_execution, mapping={"input_audio": RECORDING_URL})

    assert call_args.args[1] == {"input_audio": RECORDING_URL}


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_inputs_holding_no_recording_of_the_call_are_allowed(
    preview, call_execution, artifact_level, level
):
    artifact_level(level)
    mapping = {
        "conversation": "agent: hello\ncustomer: a table for two",
        "reference": "https://recordings.example.test/another-call.wav",
        "link": "https://provider.example.test/web-call",
        "host": "recordings.example.test",
    }

    call_args, _ = preview(call_execution, mapping=mapping)

    assert call_args.args[1] == mapping


# --- Contexts the server builds from span, trace and session ids ---------------


def evidence_execute_for(spans_by_trace, sent=None):
    """Stands in for ``simulation_recordings.evidence_execute``, which the
    evidence read looks up when it runs.

    Answers the resource mark probe, the size probe and the evidence
    statements for the traces of ``spans_by_trace`` (``{trace id:
    [(attributes, metadata[, resources]), ...]}``), each span read by the
    link resolver as the store's extraction reads it; a trace is resource
    marked where a span's resources hold a simulation mark or run field
    (``recording_resource_marks``). A trace it holds no span of has no row.
    Each statement is recorded in ``sent`` when given.
    """
    from tracer.services.simulation_recordings import (
        _mark_and_runs,
        recording_resource_marks,
        span_call_links,
    )

    def element(attributes, metadata=None, resources=None):
        links, provider = span_call_links(attributes, metadata=metadata)
        marked, refs = _mark_and_runs(attributes, metadata, resources)
        if not (links or provider or marked):
            return None
        return (
            tuple(sorted(links)),
            str(provider or ""),
            int(marked),
            tuple(sorted(refs)) if marked else (),
            0,
            (),
            (),
            (),
            "",
        )

    def execute(sql, params, settings, timeout_ms):
        if sent is not None:
            sent.append((sql, params, settings, timeout_ms))
        rows = []
        for project_id, trace_id in params["ev_pairs"]:
            spans = spans_by_trace.get(trace_id)
            if not spans:
                continue
            key = {"ev_project_id": project_id, "ev_trace_id": trace_id}
            if "AS ev_resource_mark" in sql:
                marked = any(
                    recording_resource_marks(span[2]) is not None
                    for span in spans
                    if len(span) > 2
                )
                rows.append({**key, "ev_resource_mark": int(marked)})
                continue
            if "AS ev_rows" in sql:
                rows.append({**key, "ev_rows": len(spans)})
                continue
            found = [item for span in spans if (item := element(*span)) is not None]
            rows.append(
                {
                    **key,
                    "evidence_rows": len(found),
                    "evidence": list(dict.fromkeys(found)),
                }
            )
        return rows

    return execute


def _stand_in_trace_store(monkeypatch, span, trace_spans=None):
    """Stand in for the trace store: its reader serves ``span`` and
    ``trace_spans`` (the spans of its trace, the span alone unless given),
    and the evidence read of the trace answers from those spans."""
    spans = list(trace_spans) if trace_spans is not None else [span]
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_reader",
        lambda: _Reader(span, trace_spans),
    )
    monkeypatch.setattr(
        "tracer.services.simulation_recordings.evidence_execute",
        evidence_execute_for(
            {
                str(span.trace_id): [
                    (other.span_attributes, other.metadata, other.resource_attributes)
                    for other in spans
                ]
            }
        ),
    )


class _Reader:
    """Stands in for the trace store's reader."""

    def __init__(self, span=None, trace_spans=None):
        self.span = span
        self.spans_of_trace = trace_spans

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, span_id, project_ids=None):
        return self.span

    def list_by_trace(self, trace_id, *, include_heavy=True, project_id=None):
        # The spans of the span's trace: the span alone unless given.
        if self.spans_of_trace is not None:
            return list(self.spans_of_trace)
        return [self.span] if self.span is not None else []

    def list_by_trace_ids(
        self, trace_ids, *, project_id=None, include_heavy=True, limit=None
    ):
        return self.list_by_trace(trace_ids[0], project_id=project_id)[:limit]

    def _resolve_session_ids_to_canonical(self, session_ids):
        return {session_id: session_id for session_id in session_ids}


@pytest.fixture
def server_context(monkeypatch, organization, workspace):
    """Stand in for the trace store, so the view builds a span, trace or
    session context holding ``text`` from the id it is sent."""
    project = Project.objects.create(
        name=f"playground-{uuid.uuid4()}",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )

    def seed(kind, text):
        if kind == "span":
            # A voice span: the real builder lifts its recording to the top.
            span = SimpleNamespace(
                id=str(uuid.uuid4()),
                project_id=str(project.id),
                trace_id=str(uuid.uuid4()),
                name="conversation",
                observation_type="conversation",
                input=None,
                output=None,
                span_attributes={
                    "recording_url": text,
                    "provider_transcript": [{"role": "user", "content": "Hi"}],
                },
                resource_attributes={},
                status="OK",
                status_message=None,
                model=None,
                provider=None,
                start_time=None,
                end_time=None,
                latency_ms=None,
                cost=None,
                prompt_tokens=None,
                completion_tokens=None,
                total_tokens=None,
                metadata={},
                tags=[],
            )
            _stand_in_trace_store(monkeypatch, span)
            monkeypatch.setattr(
                playground, "_chspan_to_eval_playground_view", lambda s: s
            )
            return {"span_id": span.id}
        if kind == "trace":
            trace = SimpleNamespace(
                id=uuid.uuid4(),
                project_id=project.id,
                name="Voice trace",
                session_id=None,
                metadata={"recording": text},
                tags=[],
                input=None,
                output=None,
                error=None,
                created_at=None,
            )
            monkeypatch.setattr(
                playground, "_playground_trace_and_spans", lambda *_: (trace, [])
            )
            monkeypatch.setattr(
                "tracer.services.simulation_recordings.evidence_execute",
                evidence_execute_for({str(trace.id): [({}, {})]}),
            )
            return {"trace_id": str(trace.id)}
        session_id = str(uuid.uuid4())
        fields = {
            "project_id": str(project.id),
            "display_name": "Voice session",
            "external_session_id": "voice-session",
            "bookmarked": False,
            "first_seen": None,
        }
        # The session mapping also pins the read to the organization's
        # projects (``project_ids``).
        monkeypatch.setattr(
            "tracer.services.clickhouse.v2.trace_session_dict_reader."
            "resolve_session_fields",
            lambda ids, **_kwargs: {session_id: fields},
        )
        monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", _Reader)
        monkeypatch.setattr(
            "tracer.utils.eval.build_session_context",
            lambda session: {
                "id": str(session.id),
                "traces": [{"output": f"Recording: {text}"}],
            },
        )
        return {"session_id": session_id}

    return seed


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
@pytest.mark.parametrize("kind", ["span", "trace", "session"])
@pytest.mark.parametrize(
    "text",
    [RECORDING_URL, STEREO_URL, RECORDING_URL_VARIANTS["json-escaped"]],
    ids=["recording", "stereo", "json-escaped"],
)
def test_a_recording_in_a_context_built_from_an_id_is_refused(
    playground_post, call_execution, artifact_level, server_context, level, kind, text
):
    artifact_level(level)

    response, run_eval = playground_post(call_execution, **server_context(kind, text))

    _assert_refused(response, run_eval, level)


@pytest.mark.parametrize("level", [None, *RECORDING_LEVELS])
@pytest.mark.parametrize("kind", ["span", "trace", "session"])
def test_a_context_built_from_an_id_keeps_its_recording_where_recordings_are_kept(
    preview, call_execution, artifact_level, server_context, level, kind
):
    if level is not None:
        artifact_level(level)

    call_args, _ = preview(call_execution, **server_context(kind, RECORDING_URL))

    assert RECORDING_URL in str(call_args.kwargs[f"{kind}_context"])


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
@pytest.mark.parametrize("kind", ["span", "trace", "session"])
def test_a_context_built_from_an_id_without_the_recording_is_allowed(
    preview, call_execution, artifact_level, server_context, level, kind
):
    artifact_level(level)
    other = "https://recordings.example.test/another-call.wav"

    call_args, _ = preview(call_execution, **server_context(kind, other))

    assert other in str(call_args.kwargs[f"{kind}_context"])


# --- A call_context the caller sends -----------------------------------------


def _caller_call_context():
    return {
        "id": "caller-supplied",
        "recording_url": RECORDING_URL,
        "audio_url": RECORDING_URL,
        "recordings": {"combined": RECORDING_URL, "stereo": STEREO_URL},
        "provider_call_data": _provider_call_data(),
        "call_metadata": _call_metadata(),
    }


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_caller_call_context_gives_no_recording_where_none_is_kept(
    preview, call_execution, artifact_level, level
):
    artifact_level(level)

    call_args, context = preview(call_execution, call_context=_caller_call_context())

    assert context["id"] == str(call_execution.id)
    assert "recording_url" not in context
    assert context["call_metadata"] == KEPT_METADATA
    _assert_nothing_held_back_is_sent(str(call_args))


@pytest.mark.parametrize("level", [None, *RECORDING_LEVELS])
def test_a_caller_call_context_is_replaced_where_recordings_are_kept(
    preview, call_execution, artifact_level, level
):
    if level is not None:
        artifact_level(level)

    call_args, context = preview(call_execution, call_context=_caller_call_context())

    _assert_server_context(context, call_execution, keeps_recording=True)
    _assert_nothing_held_back_is_sent(str(call_args), recordings=False)


# A call detail sent as call_context, without call_id, names its call by id.
NO_CALL_ID = {"call_id": None, "run_test_id": None}


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_call_context_id_without_call_id_gets_the_server_context(
    preview, call_execution, artifact_level, level
):
    asked = artifact_level(level)

    call_args, context = preview(
        call_execution, call_context=_call_detail(call_execution), **NO_CALL_ID
    )

    assert asked == [call_execution.test_execution.run_test_id]
    _assert_server_context(context, call_execution, keeps_recording=False)
    _assert_nothing_held_back_is_sent(str(call_args))


@pytest.mark.parametrize("level", [None, *RECORDING_LEVELS])
def test_a_call_context_id_without_call_id_keeps_the_recording_where_kept(
    preview, call_execution, artifact_level, level
):
    if level is not None:
        artifact_level(level)

    call_args, context = preview(
        call_execution, call_context=_call_detail(call_execution), **NO_CALL_ID
    )

    _assert_server_context(context, call_execution, keeps_recording=True)
    _assert_nothing_held_back_is_sent(str(call_args), recordings=False)


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_call_context_id_without_call_id_refuses_a_recording_in_the_mapping(
    playground_post, call_execution, artifact_level, level
):
    artifact_level(level)

    response, run_eval = playground_post(
        call_execution,
        call_context=_call_detail(call_execution),
        mapping={"audio_url": RECORDING_URL_VARIANTS["percent-encoded"]},
        **NO_CALL_ID,
    )

    _assert_refused(response, run_eval, level)


@pytest.mark.parametrize("call_id", ["random", "not-a-call-id", "other-org"])
def test_a_call_context_id_outside_the_callers_scope_is_refused(
    playground_post, call_execution, other_org_call, call_id
):
    named = {
        "random": str(uuid.uuid4()),
        "not-a-call-id": "not-a-call-id",
        "other-org": str(other_org_call.id),
    }[call_id]

    response, run_eval = playground_post(
        call_execution,
        call_context=_call_detail(call_execution, call_id=named),
        **NO_CALL_ID,
    )

    _assert_unavailable(response, run_eval)


# --- Composite runs -----------------------------------------------------------


@pytest.fixture
def composite_post(auth_client, monkeypatch, organization, workspace):
    """Post a composite run, saved or ad hoc; returns the response and the
    stand-in for the children's execution."""
    suffix = uuid.uuid4().hex[:8]
    child = EvalTemplate.no_workspace_objects.create(
        name=f"recording-gate-child-{suffix}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "Pass/Fail"},
        visible_ui=True,
    )
    parent = EvalTemplate.no_workspace_objects.create(
        name=f"recording-gate-composite-{suffix}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={},
        visible_ui=True,
        template_type="composite",
        aggregation_enabled=True,
        aggregation_function="weighted_avg",
    )
    CompositeEvalChild.objects.create(parent=parent, child=child, order=0, weight=1.0)
    execute = Mock(
        return_value=CompositeRunOutcome(
            child_results=[],
            aggregate_score=None,
            aggregate_pass=None,
            summary=None,
            error_localizer_results=None,
        )
    )
    monkeypatch.setattr(
        "model_hub.utils.composite_execution.execute_composite_children_sync",
        execute,
    )

    def post(route, call_context, **extra):
        execute.reset_mock()
        body = {"mapping": {}, "model": "", "config": {}}
        if call_context is not None:
            body["call_context"] = call_context
        if route == "saved":
            url = f"/model-hub/eval-templates/{parent.id}/composite/execute/"
        else:
            url = "/model-hub/eval-templates/composite/execute-adhoc/"
            body["child_template_ids"] = [str(child.id)]
        body.update(extra)
        response = auth_client.post(url, body, format="json")
        return response, execute

    post.child_id = str(child.id)
    return post


def _executed_call_context(response, execute):
    assert response.status_code == 200, response.data
    execute.assert_called_once()
    return execute.call_args.kwargs["call_context"]


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
@pytest.mark.parametrize("route", COMPOSITE_ROUTES)
def test_a_composite_run_on_a_call_gets_the_server_context_without_a_recording(
    composite_post, call_execution, artifact_level, level, route
):
    asked = artifact_level(level)

    response, execute = composite_post(route, _call_detail(call_execution))

    context = _executed_call_context(response, execute)
    assert asked == [call_execution.test_execution.run_test_id]
    _assert_server_context(context, call_execution, keeps_recording=False)
    _assert_nothing_held_back_is_sent(str(execute.call_args))


@pytest.mark.parametrize("level", [None, *RECORDING_LEVELS])
@pytest.mark.parametrize("route", COMPOSITE_ROUTES)
def test_a_composite_run_on_a_call_keeps_the_recording_where_kept(
    composite_post, call_execution, artifact_level, level, route
):
    if level is not None:
        artifact_level(level)

    response, execute = composite_post(
        route,
        _call_detail(call_execution),
        mapping={"audio_url": RECORDING_URL},
    )

    context = _executed_call_context(response, execute)
    _assert_server_context(context, call_execution, keeps_recording=True)
    _assert_nothing_held_back_is_sent(str(execute.call_args), recordings=False)
    assert execute.call_args.kwargs["mapping"] == {"audio_url": RECORDING_URL}


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
@pytest.mark.parametrize("route", COMPOSITE_ROUTES)
@pytest.mark.parametrize(
    "extra",
    [
        {"mapping": {"audio_url": RECORDING_URL}},
        {"mapping": {"audio": RECORDING_URL_VARIANTS["percent-encoded"]}},
        {"mapping": {"audio": RECORDING_URL_VARIANTS["re-signed"]}},
        {"config": {"params": {"reference": STEREO_URL}}},
        {"span_context": {"recording_url": PROVIDER_RECORDING_URLS[0]}},
        {"trace_context": {"metadata": {"audio": METADATA_RECORDING_URLS[0]}}},
        {"session_context": {"traces": [METADATA_RECORDING_URLS[1]]}},
        {"row_context": {"audio": RECORDING_URL_VARIANTS["json-escaped"]}},
        {"input_data_types": {METADATA_RECORDING_URLS[3]: "audio"}},
    ],
    ids=[
        "mapping",
        "mapping-percent-encoded",
        "mapping-re-signed",
        "config-params",
        "span-context",
        "trace-context",
        "session-context",
        "row-context-escaped",
        "input-data-types",
    ],
)
def test_a_composite_run_holding_a_recording_is_refused(
    composite_post, call_execution, artifact_level, level, route, extra
):
    artifact_level(level)

    response, execute = composite_post(route, _call_detail(call_execution), **extra)

    _assert_refused(response, execute, level)


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_an_adhoc_composite_child_config_holding_a_recording_is_refused(
    composite_post, call_execution, artifact_level, level
):
    artifact_level(level)
    child_configs = {composite_post.child_id: {"params": {"reference": RECORDING_URL}}}

    response, execute = composite_post(
        "adhoc", _call_detail(call_execution), child_configs=child_configs
    )

    _assert_refused(response, execute, level)


@pytest.mark.parametrize("route", COMPOSITE_ROUTES)
@pytest.mark.parametrize("call_id", ["random", "not-a-call-id", "other-org"])
def test_a_composite_call_context_id_outside_the_callers_scope_is_refused(
    composite_post, call_execution, other_org_call, route, call_id
):
    named = {
        "random": str(uuid.uuid4()),
        "not-a-call-id": "not-a-call-id",
        "other-org": str(other_org_call.id),
    }[call_id]

    response, execute = composite_post(
        route, _call_detail(call_execution, call_id=named)
    )

    _assert_unavailable(response, execute)


# --- Gathering and matching a call's recordings ---------------------------------


def test_call_recording_urls_gathers_every_recording_of_the_call():
    call = SimpleNamespace(
        recording_url=RECORDING_URL,
        stereo_recording_url=STEREO_URL,
        provider_call_data=_provider_call_data(),
        call_metadata=_call_metadata(),
    )

    assert playground.call_recording_urls(call) == set(ALL_RECORDING_URLS)


def test_call_recording_urls_keeps_only_non_empty_url_strings():
    url = "https://recordings.example.test/alk-stereo.wav"
    call = SimpleNamespace(
        recording_url="",
        stereo_recording_url=None,
        provider_call_data=None,
        call_metadata={
            "alk_recording_artifacts": {
                "stereo": {
                    "sha256": "0123abcd",
                    "object_key": "alk/call/stereo/0123abcd.wav",
                    "recording_url": url,
                }
            },
            "recording_enabled": "yes",
            "audio_url": "   ",
        },
    )

    assert playground.call_recording_urls(call) == {url}


def test_call_recording_urls_traverses_json_string_values():
    nested_url = "https://recordings.example.test/json-nested.wav"
    double_url = "https://recordings.example.test/json-double.wav"
    list_url = "https://recordings.example.test/json-list.wav"
    ignored_url = "https://example.test/not-a-recording.html"
    call = SimpleNamespace(
        recording_url=None,
        stereo_recording_url=None,
        provider_call_data={
            "raw_payload": json.dumps(
                {
                    "artifact": {"recording_url": nested_url},
                    "nested_json": json.dumps({"stereoRecordingUrl": double_url}),
                    "docs_url": ignored_url,
                }
            ),
        },
        call_metadata={
            "serialized_list": json.dumps([{"recordings": [list_url]}]),
        },
    )

    found = playground.call_recording_urls(call)
    assert found == {nested_url, double_url, list_url}
    assert playground.payload_holds_any({"mapping": {"audio": nested_url}}, found)
    assert playground.payload_holds_any({"mapping": {"audio": double_url}}, found)
    assert playground.payload_holds_any({"mapping": {"audio": list_url}}, found)
    assert not playground.payload_holds_any({"mapping": {"docs": ignored_url}}, found)


def test_call_recording_urls_extracts_url_from_unparsable_json_under_recording_key():
    url = "https://recordings.example.test/truncated-json.wav"
    call = SimpleNamespace(
        recording_url=None,
        stereo_recording_url=None,
        provider_call_data={"recording_blob": f'{{"url": "{url}"'},
        call_metadata=None,
    )

    assert playground.call_recording_urls(call) == {url}


def test_payload_holds_any_with_no_urls_is_false():
    assert not playground.payload_holds_any({"mapping": {"a": "b"}}, set())


@pytest.mark.parametrize("variant", VARIANTS, ids=VARIANT_IDS)
def test_payload_holds_any_finds_a_re_encoded_recording(variant):
    payload = {"mapping": {"audio": f"Listen: {variant} (combined)"}}

    assert playground.payload_holds_any(payload, {RECORDING_URL})


def test_payload_holds_any_finds_a_signed_recording_without_its_query():
    signed = "https://cdn.example.test/rec/call.wav?X-Amz-Signature=0123abcd"

    assert playground.payload_holds_any(
        {"audio": "https://CDN.example.test/rec/call.wav"}, {signed}
    )


@pytest.mark.parametrize(
    "text",
    [
        "https://recordings.example.test/another-call.wav",
        "recordings.example.test",
        "https://recordings.example.test/",
        "call-combined.wav",
    ],
)
def test_payload_holds_any_ignores_other_urls_and_a_bare_host(text):
    assert not playground.payload_holds_any({"audio": text}, {RECORDING_URL})


# --- The call a run was checked against, for its log ---------------------------


@pytest.mark.parametrize("level", [None, *RECORDING_LEVELS, *NO_RECORDING_LEVELS])
def test_a_run_on_a_call_hands_the_call_id_on_for_its_log(
    preview, call_execution, artifact_level, level
):
    if level is not None:
        artifact_level(level)

    call_args, _ = preview(call_execution)

    assert call_args.kwargs["playground_call_id"] == str(call_execution.id)


def test_a_run_on_no_call_hands_no_call_id_on(preview, call_execution):
    call_args, _ = preview(call_execution, **NO_CALL_ID)

    assert call_args.kwargs["playground_call_id"] is None


# --- A span linked to a simulation call ----------------------------------------


def _linked_span(project, call_execution_id):
    """A voice span pulled from a provider, linked to a simulation call."""
    from tracer.services.simulation_visibility import SIMULATION_MARK_KEY

    combined, mono = PROVIDER_RECORDING_URLS
    raw_log = json.dumps(
        {
            "recordingUrl": combined,
            "stereoRecordingUrl": STEREO_URL,
            "artifact": {"recording": {"mono": {"combinedUrl": mono}}},
            "endedReason": "customer-ended-call",
        }
    )
    return SimpleNamespace(
        id=str(uuid.uuid4()),
        project_id=str(project.id),
        trace_id=str(uuid.uuid4()),
        name="conversation",
        observation_type="conversation",
        input=None,
        output=None,
        span_attributes={
            SIMULATION_MARK_KEY: str(call_execution_id),
            "recording_url": RECORDING_URL,
            "conversation.recording.stereo": STEREO_URL,
            "raw_log": raw_log,
            "provider_transcript": [{"role": "user", "content": "Hi"}],
        },
        resource_attributes={},
        status="OK",
        status_message=None,
        model=None,
        provider="vapi",
        start_time=None,
        end_time=None,
        latency_ms=None,
        cost=None,
        prompt_tokens=None,
        completion_tokens=None,
        total_tokens=None,
        metadata={},
        tags=[],
    )


@pytest.fixture
def linked_span(monkeypatch, organization, workspace):
    """Stand in for the trace store with a span linked to the given call id;
    returns the request fields that name the span."""
    project = Project.objects.create(
        name=f"playground-linked-{uuid.uuid4()}",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )

    def seed(call_execution_id):
        span = _linked_span(project, call_execution_id)
        _stand_in_trace_store(monkeypatch, span)
        monkeypatch.setattr(playground, "_chspan_to_eval_playground_view", lambda s: s)
        return {"span_id": span.id}

    return seed


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_span_linked_to_the_call_is_handed_over_without_its_recordings(
    preview, call_execution, artifact_level, linked_span, level
):
    artifact_level(level)

    call_args, _ = preview(call_execution, **linked_span(call_execution.id))

    span_context = call_args.kwargs["span_context"]
    assert "recording_url" not in span_context
    assert "stereo_recording_url" not in span_context
    assert "customer-ended-call" in span_context["span_attributes"]["raw_log"]
    _assert_nothing_held_back_is_sent(str(span_context))


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_span_linked_to_another_call_of_a_no_recording_run_loses_its_recordings(
    preview, call_execution, organization, workspace, artifact_level, linked_span, level
):
    # The span's own call is the one asked about, not the call the run names.
    artifact_level(level)
    other = _create_call(organization, workspace)

    call_args, _ = preview(call_execution, **NO_CALL_ID, **linked_span(other.id))

    span_context = call_args.kwargs["span_context"]
    assert "recording_url" not in span_context
    _assert_nothing_held_back_is_sent(str(span_context))


@pytest.mark.parametrize("level", [None, *RECORDING_LEVELS])
def test_a_span_linked_to_a_call_keeps_its_recordings_where_kept(
    preview, call_execution, artifact_level, linked_span, level
):
    if level is not None:
        artifact_level(level)

    call_args, _ = preview(call_execution, **linked_span(call_execution.id))

    assert call_args.kwargs["span_context"]["recording_url"] == RECORDING_URL


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_span_whose_link_is_not_a_call_id_is_left_as_it_is(
    preview, call_execution, artifact_level, linked_span, level
):
    artifact_level(level)

    call_args, _ = preview(call_execution, **NO_CALL_ID, **linked_span("not-a-call-id"))

    assert call_args.kwargs["span_context"]["recording_url"] == RECORDING_URL


@pytest.mark.parametrize("link", ["random", "other-org"])
def test_a_span_whose_call_id_names_no_call_of_the_organization_loses_every_url(
    preview, call_execution, other_org_call, linked_span, link
):
    # The link cannot be checked: the span is handed over without its
    # recordings, and with no URL at all.
    linked = {
        "random": str(uuid.uuid4()),
        "other-org": str(other_org_call.id),
    }[link]

    call_args, _ = preview(call_execution, **NO_CALL_ID, **linked_span(linked))

    span_context = call_args.kwargs["span_context"]
    assert "recording_url" not in span_context
    assert "stereo_recording_url" not in span_context
    assert "://" not in str(span_context)
    assert "customer-ended-call" in span_context["span_attributes"]["raw_log"]
    _assert_nothing_held_back_is_sent(str(span_context))


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_an_unlinked_span_holding_the_named_calls_recording_is_still_refused(
    playground_post, call_execution, artifact_level, linked_span, level
):
    # The link is not a call id, so it names no call and the span is not
    # changed; the check on the final inputs still refuses the run.
    artifact_level(level)

    response, run_eval = playground_post(call_execution, **linked_span("not-a-call-id"))

    _assert_refused(response, run_eval, level)


@pytest.fixture
def row_linked_span(monkeypatch, organization, workspace):
    """Stand in for the trace store with a span that links no call itself,
    whose trace's Postgres trace row links the given call id in its own
    metadata; returns the request fields that name the span."""
    from tracer.models.trace import Trace
    from tracer.services.simulation_visibility import SIMULATION_MARK_KEY

    project = Project.objects.create(
        name=f"playground-row-linked-{uuid.uuid4()}",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )

    def seed(call_execution_id):
        span = _linked_span(project, call_execution_id)
        del span.span_attributes[SIMULATION_MARK_KEY]
        Trace.objects.create(
            id=span.trace_id,
            project=project,
            name="Voice trace",
            metadata={"call_execution_id": str(call_execution_id)},
        )
        _stand_in_trace_store(monkeypatch, span)
        monkeypatch.setattr(playground, "_chspan_to_eval_playground_view", lambda s: s)
        return {"span_id": span.id}

    return seed


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_span_whose_trace_row_alone_links_the_call_is_handed_over_without_urls(
    preview, call_execution, artifact_level, row_linked_span, level
):
    # No span links the call: its trace row does, in its own metadata. The
    # run names no call, so the span context alone keeps the recordings out,
    # and every other URL with them.
    artifact_level(level)

    call_args, _ = preview(
        call_execution, **NO_CALL_ID, **row_linked_span(call_execution.id)
    )

    span_context = call_args.kwargs["span_context"]
    assert "recording_url" not in span_context
    assert "stereo_recording_url" not in span_context
    assert "://" not in str(span_context)
    assert "customer-ended-call" in span_context["span_attributes"]["raw_log"]
    _assert_nothing_held_back_is_sent(str(span_context))
    # A run that keeps its recordings is handed the span as it is read.
    artifact_level("full")
    call_args, _ = preview(
        call_execution, **NO_CALL_ID, **row_linked_span(call_execution.id)
    )
    assert call_args.kwargs["span_context"]["recording_url"] == RECORDING_URL


@pytest.fixture
def child_span(monkeypatch, organization, workspace):
    """Stand in for the trace store with a trace whose root span is linked to
    the given call id, and a child span of it that links no call itself and
    holds a copy of the root's recording, as a TTS span does; returns the
    request fields that name the child span."""
    project = Project.objects.create(
        name=f"playground-child-{uuid.uuid4()}",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )

    def seed(call_execution_id):
        root = _linked_span(project, call_execution_id)
        child = SimpleNamespace(
            **{
                **vars(root),
                "id": str(uuid.uuid4()),
                "name": "tts",
                "observation_type": "tts",
                "provider": None,
                "span_attributes": {"tts.audio": RECORDING_URL, "tts.voice": "alloy"},
            }
        )
        _stand_in_trace_store(monkeypatch, child, [root, child])
        monkeypatch.setattr(playground, "_chspan_to_eval_playground_view", lambda s: s)
        return {"span_id": child.id}

    return seed


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_child_span_of_a_trace_linked_to_the_call_is_handed_over_without_recordings(
    preview, call_execution, artifact_level, child_span, level
):
    # The child links no call itself; its trace's root does. The run names no
    # call, so the span context alone keeps the recording out.
    artifact_level(level)

    call_args, _ = preview(
        call_execution, **NO_CALL_ID, **child_span(call_execution.id)
    )

    span_context = call_args.kwargs["span_context"]
    assert span_context["span_attributes"] == {"tts.voice": "alloy"}
    _assert_nothing_held_back_is_sent(str(span_context))


@pytest.mark.parametrize("level", [None, *RECORDING_LEVELS])
def test_a_child_span_of_a_trace_whose_call_keeps_recordings_is_unchanged(
    preview, call_execution, artifact_level, child_span, level
):
    if level is not None:
        artifact_level(level)

    call_args, _ = preview(call_execution, **child_span(call_execution.id))

    assert call_args.kwargs["span_context"]["span_attributes"] == {
        "tts.audio": RECORDING_URL,
        "tts.voice": "alloy",
    }


def test_a_span_whose_trace_evidence_read_fails_is_not_handed_over(
    preview, call_execution, child_span, monkeypatch
):
    # The evidence read of the child's trace runs out of time: no verdict is
    # reached, so no span context is handed over.
    from tracer.services import simulation_recordings
    from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded

    fields = child_span(call_execution.id)

    def unavailable(sql, params, settings, timeout_ms):
        raise ReadDeadlineExceeded("read deadline exceeded")

    monkeypatch.setattr(simulation_recordings, "evidence_execute", unavailable)

    call_args, _ = preview(call_execution, **NO_CALL_ID, **fields)

    assert call_args.kwargs["span_context"] is None


def test_a_span_of_a_trace_over_the_evidence_bound_is_handed_over_with_no_url(
    preview, call_execution, artifact_level, child_span, monkeypatch
):
    # The child's trace holds two rows, one more than the evidence bound: it
    # is served in strict mode, though its call keeps recordings.
    from tracer.services import simulation_recordings

    artifact_level("full")
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_MAX_ROWS", 1)

    call_args, _ = preview(
        call_execution, **NO_CALL_ID, **child_span(call_execution.id)
    )

    span_context = call_args.kwargs["span_context"]
    assert span_context["span_attributes"]["tts.voice"] == "alloy"
    assert "://" not in str(span_context)


@pytest.fixture
def linked_trace(monkeypatch, organization, workspace):
    """Stand in for the trace store with a trace whose one span is linked to
    the given call id, and whose own metadata and output hold ``url``;
    returns the request fields that name the trace."""
    project = Project.objects.create(
        name=f"playground-trace-{uuid.uuid4()}",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )

    def seed(call_execution_id, url):
        span = _linked_span(project, call_execution_id)
        span.parent_span_id = None
        trace = SimpleNamespace(
            id=uuid.uuid4(),
            project_id=project.id,
            name="Voice trace",
            session_id=None,
            metadata={"audio": url, "note": "kept"},
            tags=[],
            input=None,
            output=url,
            error=None,
            created_at=None,
        )
        monkeypatch.setattr(
            playground, "_playground_trace_and_spans", lambda *_: (trace, [span])
        )
        monkeypatch.setattr(playground, "_chspan_to_eval_playground_view", lambda s: s)
        monkeypatch.setattr(
            "tracer.services.simulation_recordings.evidence_execute",
            evidence_execute_for(
                {
                    str(trace.id): [
                        (span.span_attributes, span.metadata, span.resource_attributes)
                    ]
                }
            ),
        )
        return {"trace_id": str(trace.id)}

    return seed


# The trace holds a recording only the linked call itself names (its
# metadata), and one its span names.
TRACE_URLS = (METADATA_RECORDING_URLS[0], STEREO_URL)


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
@pytest.mark.parametrize("url", TRACE_URLS, ids=["call-own", "span"])
def test_a_trace_whose_span_links_the_call_is_handed_over_without_its_recordings(
    preview, call_execution, artifact_level, linked_trace, level, url
):
    artifact_level(level)

    call_args, _ = preview(
        call_execution, **NO_CALL_ID, **linked_trace(call_execution.id, url)
    )

    trace_context = call_args.kwargs["trace_context"]
    assert url not in str(trace_context)
    assert trace_context["metadata"]["note"] == "kept"
    assert trace_context["name"] == "Voice trace"
    assert trace_context["span_count"] == 1


@pytest.mark.parametrize("level", [None, *RECORDING_LEVELS])
def test_a_trace_whose_span_links_the_call_keeps_its_recordings_where_kept(
    preview, call_execution, artifact_level, linked_trace, level
):
    if level is not None:
        artifact_level(level)
    url = METADATA_RECORDING_URLS[0]

    call_args, _ = preview(
        call_execution, **NO_CALL_ID, **linked_trace(call_execution.id, url)
    )

    assert call_args.kwargs["trace_context"]["output"] == url


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_trace_whose_span_link_is_not_a_call_id_is_left_as_it_is(
    preview, call_execution, artifact_level, linked_trace, level
):
    artifact_level(level)

    call_args, _ = preview(
        call_execution, **NO_CALL_ID, **linked_trace("not-a-call-id", STEREO_URL)
    )

    assert call_args.kwargs["trace_context"]["output"] == STEREO_URL


def test_a_trace_whose_span_call_id_names_no_call_of_the_organization_loses_every_url(
    preview, call_execution, linked_trace
):
    # The link cannot be checked: the trace is handed over without the
    # recordings, and with no URL at all.
    call_args, _ = preview(
        call_execution, **NO_CALL_ID, **linked_trace(uuid.uuid4(), STEREO_URL)
    )

    trace_context = call_args.kwargs["trace_context"]
    assert "://" not in str(trace_context)
    assert trace_context["metadata"]["note"] == "kept"
    assert trace_context["name"] == "Voice trace"


def test_span_for_run_leaves_flags_and_other_fields_in_place(
    call_execution, monkeypatch
):
    from model_hub.utils.eval_playground_span_context import (
        build_span_context,
        span_for_run,
    )

    monkeypatch.setattr(
        "simulate.services.harness_evals.harness_artifact_level",
        lambda run_test_id: "traces",
    )
    span = build_span_context(_linked_span(SimpleNamespace(id="p"), call_execution.id))
    span["span_attributes"]["recording_enabled"] = True
    organization = call_execution.test_execution.run_test.organization

    served = span_for_run(span, organization)

    assert "recording_url" not in served
    assert served["span_attributes"]["recording_enabled"] is True
    assert served["transcript"] == span["transcript"]
    assert served["ended_reason"] == span["ended_reason"]
    _assert_nothing_held_back_is_sent(str(served))
    # The span it was handed is left as it is.
    assert span["recording_url"] == RECORDING_URL


def test_span_for_run_drops_the_same_recording_under_any_key(
    call_execution, monkeypatch
):
    from model_hub.utils.eval_playground_span_context import span_for_run

    monkeypatch.setattr(
        "simulate.services.harness_evals.harness_artifact_level",
        lambda run_test_id: "traces",
    )
    span = {
        "id": "span",
        "span_attributes": {
            "fi.simulator.call_execution_id": str(call_execution.id),
            "recording_url": RECORDING_URL,
            # The same recording under keys that name no recording.
            "gen_ai.audio.url": RECORDING_URL,
            "audio": {"files": [RECORDING_URL_VARIANTS["upper-cased"], "keep-me"]},
        },
    }

    served = span_for_run(span, call_execution.test_execution.run_test.organization)

    assert "gen_ai.audio.url" not in served["span_attributes"]
    assert served["span_attributes"]["audio"] == {"files": ["keep-me"]}
    assert RECORDING_URL.lower() not in str(served).lower()


# --- Session mapping paths -----------------------------------------------------


def _session_mapping_through_a_linked_span(monkeypatch, call_id):
    """Resolve every session mapping path to the attributes of one voice span
    linked to ``call_id``, through the real span path walker."""
    from tracer.services.simulation_visibility import SIMULATION_MARK_KEY
    from tracer.utils import eval as eval_utils

    attributes = {
        SIMULATION_MARK_KEY: str(call_id),
        "conversation.recording.stereo": STEREO_URL,
        # The same recording under a key that names none.
        "gen_ai.audio.url": STEREO_URL,
        "call.status": "ended",
    }
    monkeypatch.setattr(
        "tracer.utils.attribute_accessor.get_span_attributes",
        lambda span: attributes,
    )

    def resolve(mapping, session, template_id):
        resolved = {}
        for key, path in mapping.items():
            value = eval_utils._resolve_span_path(object(), path)
            resolved[key] = (
                "" if value is eval_utils._MISSING else eval_utils._mapped_json(value)
            )
        return resolved

    monkeypatch.setattr(eval_utils, "_process_session_mapping", resolve)


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_session_mapping_reads_a_linked_span_without_its_recordings(
    preview, call_execution, artifact_level, server_context, monkeypatch, level
):
    artifact_level(level)
    _session_mapping_through_a_linked_span(monkeypatch, call_execution.id)

    call_args, _ = preview(
        call_execution,
        **NO_CALL_ID,
        **server_context("session", "no recording here"),
        mapping_paths={
            "attributes": "span_attributes",
            "stereo": "span_attributes.conversation.recording.stereo",
        },
    )

    mapping = call_args.args[1]
    assert "call.status" in mapping["attributes"]
    assert mapping["stereo"] == ""
    _assert_nothing_held_back_is_sent(str(mapping))


@pytest.mark.parametrize("level", [None, *RECORDING_LEVELS])
def test_a_session_mapping_keeps_a_linked_spans_recordings_where_kept(
    preview, call_execution, artifact_level, server_context, monkeypatch, level
):
    if level is not None:
        artifact_level(level)
    _session_mapping_through_a_linked_span(monkeypatch, call_execution.id)

    call_args, _ = preview(
        call_execution,
        **NO_CALL_ID,
        **server_context("session", "no recording here"),
        mapping_paths={"stereo": "span_attributes.conversation.recording.stereo"},
    )

    assert call_args.args[1]["stereo"] == STEREO_URL


def test_the_session_mapping_gate_is_reset_after_the_request(
    preview, call_execution, artifact_level, server_context, monkeypatch
):
    from tracer.utils import eval as eval_utils

    artifact_level("traces")
    _session_mapping_through_a_linked_span(monkeypatch, call_execution.id)

    preview(
        call_execution,
        **NO_CALL_ID,
        **server_context("session", "no recording here"),
        mapping_paths={"stereo": "span_attributes.conversation.recording.stereo"},
    )

    # Eval tasks read spans as stored.
    assert eval_utils._span_attributes_gate.get() is None
    assert (
        eval_utils._resolve_span_path(
            object(), "span_attributes.conversation.recording.stereo"
        )
        == STEREO_URL
    )
