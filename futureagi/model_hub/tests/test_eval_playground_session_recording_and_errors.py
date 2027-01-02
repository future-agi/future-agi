"""Eval playground session mapping errors and session_context name gating.

Covers two behaviours on ``POST /model-hub/eval-playground/``:
1. A mapping the user can fix (``EvalInputError``) answers 400 and names the
   field; any other ``ValueError`` from session mapping resolution answers with
   a fixed 400 message. Both log only the error class, never exception text.
2. ``session_context`` serves trace and span names (and the session's own name
   when any trace is withheld) according to the recording rules — covering
   live links, superseded/deleted stored rows (even in an organization with no
   simulation runs), Postgres trace-row metadata links, collector-only traces,
   and fail-closed handling that logs only the error class on read failure.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, create_autospec

import pytest
from structlog.testing import capture_logs

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.tests.test_eval_playground_call_recording_gate import (
    _create_call,
    evidence_execute_for,
)
from model_hub.views import separate_evals as playground
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.span_reader import (
    _DATA_KEYS,
    CHSpanReader,
    _row_to_chspan,
)
from tracer.services.simulation_visibility import (
    RESOURCE_MARK_KEY,
    SIMULATION_MARK_KEY,
)

pytestmark = pytest.mark.django_db

START = datetime(2026, 11, 3, 12, tzinfo=UTC)
NO_RECORDING_LEVELS = ("metadata-only", "traces")
RECORDING_LEVELS = (None, "traces-and-recordings", "full")

TRACE_URL = "https://recordings.example.test/session-trace-name.wav"
ROOT_SPAN_URL = "https://recordings.example.test/session-root-span.wav"
CHILD_SPAN_URL = "https://recordings.example.test/session-child-span.wav"
SESSION_URL = "https://recordings.example.test/session-display-name.wav"
KEPT_TRACE_URL = "https://recordings.example.test/regular-trace-name.wav"
KEPT_SPAN_URL = "https://recordings.example.test/regular-span-name.wav"

FIXED_MAPPING_ERROR = "Session mapping could not be resolved"
MAPPING_FAILED_EVENT = "eval_playground_session_mapping_failed"
SESSION_UNAVAILABLE_EVENT = "playground_session_context_unavailable"


def _only_event(logs: list[dict], event: str) -> dict:
    matches = [entry for entry in logs if entry.get("event") == event]
    assert len(matches) == 1, matches
    return matches[0]


def _ch_span(
    project_id: str,
    session_id: str,
    trace_id: str,
    *,
    span_id: str | None = None,
    parent_span_id: str = "",
    name: str = "span",
    start_time: datetime = START,
    attrs_string: dict[str, str] | None = None,
    metadata: dict | None = None,
    resource_attrs: dict | None = None,
):
    """Build a decoded CHSpan row matching the production ClickHouse decoder."""
    row = dict.fromkeys(_DATA_KEYS, "")
    row.update(
        id=span_id or str(uuid.uuid4()),
        project_id=project_id,
        trace_id=trace_id,
        trace_session_id=session_id,
        parent_span_id=parent_span_id,
        name=name,
        observation_type="llm",
        start_time=start_time,
        end_time=start_time + timedelta(seconds=1),
        latency_ms=1000,
        status="OK",
        total_tokens=10,
        prompt_tokens=6,
        completion_tokens=4,
        cost=0.0,
        attrs_string=dict(attrs_string or {}),
        attrs_number={},
        attrs_bool={},
        is_deleted=0,
        streaming=None,
        temperature=None,
        top_p=None,
        max_tokens=None,
        metadata=json.dumps(metadata or {}),
        resource_attrs=json.dumps(resource_attrs or {}),
        attributes_extra="{}",
        tags="[]",
        span_events="[]",
    )
    return _row_to_chspan(tuple(row[key] for key in _DATA_KEYS))


@pytest.fixture
def project(organization, workspace):
    return Project.objects.create(
        name=f"playground-session-rules-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )


@pytest.fixture
def eval_template(organization, workspace):
    return EvalTemplate.no_workspace_objects.create(
        name=f"playground-session-template-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={},
    )


@pytest.fixture
def set_artifact_level(monkeypatch):
    def _set(level: str | None) -> None:
        monkeypatch.setattr(
            "simulate.services.harness_evals.harness_artifact_level",
            lambda _run_test_id: level,
        )
        monkeypatch.setattr(
            "simulate.services.harness_evals.harness_artifact_levels",
            lambda run_test_ids: {str(rt_id): level for rt_id in run_test_ids},
        )

    return _set


@pytest.fixture
def harness(auth_client, project, eval_template, monkeypatch):
    """Real POST /model-hub/eval-playground/ harness with stand-in CH store."""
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

    def seed_session(
        *,
        session_id: str,
        display_name: str,
        trace_ids: list[str],
        spans: list,
        evidence_spans_by_trace: dict[str, list[tuple]],
    ) -> None:
        fields = {
            "project_id": str(project.id),
            "display_name": display_name,
            "external_session_id": f"ext-{session_id[:8]}",
            "bookmarked": False,
            "first_seen": START,
        }
        monkeypatch.setattr(
            "tracer.services.clickhouse.v2.trace_session_dict_reader."
            "resolve_session_fields",
            lambda _ids, **_kwargs: {session_id: fields},
        )
        reader = create_autospec(CHSpanReader, instance=True)
        reader.__enter__.return_value = reader
        canonical = {session_id: session_id}
        reader._resolve_session_ids_to_canonical.return_value = canonical
        reader.session_trace_ids.return_value = list(trace_ids)
        reader.list_by_session.return_value = list(spans)
        monkeypatch.setattr(
            "tracer.services.clickhouse.v2.get_reader",
            lambda: reader,
        )
        monkeypatch.setattr(
            "tracer.services.simulation_recordings.evidence_execute",
            evidence_execute_for(evidence_spans_by_trace),
        )

    def post(session_id: str, **overrides):
        run_eval.reset_mock()
        body: dict = {
            "template_id": str(eval_template.id),
            "session_id": session_id,
            "model": "",
            "config": {"data_injection": {"session_context": True}},
        }
        body.update(overrides)
        return auth_client.post("/model-hub/eval-playground/", body, format="json")

    return {"post": post, "seed_session": seed_session, "run_eval": run_eval}


def test_session_mapping_without_the_mapped_field_names_it(harness):
    session_id = str(uuid.uuid4())
    harness["seed_session"](
        session_id=session_id,
        display_name="Mapping session",
        trace_ids=[],
        spans=[],
        evidence_spans_by_trace={},
    )

    response = harness["post"](
        session_id,
        mapping_paths={"output": "traces.0.output"},
    )

    assert response.status_code == 400
    assert response.data["message"] == (
        "Required attribute 'traces.0.output' for key 'output' not found "
        f"on session {session_id}"
    )
    harness["run_eval"].assert_not_called()


def test_session_mapping_value_error_shows_only_input_errors_and_logs_class_only(
    harness, monkeypatch
):
    session_id = str(uuid.uuid4())
    harness["seed_session"](
        session_id=session_id,
        display_name="Mapping session",
        trace_ids=[],
        spans=[],
        evidence_spans_by_trace={},
    )

    # Real _process_session_mapping raises EvalInputError(ValueError) carrying
    # the session id and the caller's mapping key/type; the response shows it
    # and logs must record only the exception class.
    with capture_logs() as real_logs:
        real_response = harness["post"](
            session_id,
            mapping_paths={"input": 12345},
        )

    assert real_response.status_code == 400
    assert real_response.data["message"] == (
        "Mapping value for key 'input' must be an attribute path string, "
        f"got int, on session {session_id}"
    )
    harness["run_eval"].assert_not_called()
    real_warning = _only_event(real_logs, MAPPING_FAILED_EVENT)
    assert real_warning["error_type"] == "EvalInputError"
    assert real_warning["log_level"] == "warning"
    assert "attribute path string" not in repr(real_logs)
    assert not [e for e in real_logs if e.get("exc_info")]

    # Any other ValueError from session mapping must reply with the fixed
    # message without leaking its detail to the HTTP response or logs.
    sentinel = "synthetic-mapping-detail-7b2e"
    monkeypatch.setattr(
        "tracer.utils.eval._process_session_mapping",
        Mock(side_effect=ValueError(sentinel)),
    )
    with capture_logs() as sentinel_logs:
        sentinel_response = harness["post"](
            session_id,
            mapping_paths={"input": "traces.0.input"},
        )

    assert sentinel_response.status_code == 400
    assert sentinel_response.data["message"] == FIXED_MAPPING_ERROR
    assert sentinel not in str(sentinel_response.data)
    assert sentinel not in repr(sentinel_logs)
    sentinel_warning = _only_event(sentinel_logs, MAPPING_FAILED_EVENT)
    assert sentinel_warning["error_type"] == "ValueError"
    assert sentinel_warning["log_level"] == "warning"
    harness["run_eval"].assert_not_called()


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_session_context_omits_urls_in_not_served_trace_and_span_names(
    harness, organization, workspace, project, set_artifact_level, level
):
    call = _create_call(organization, workspace)
    set_artifact_level(level)

    session_id = str(uuid.uuid4())
    withheld_trace = Trace.objects.create(
        project=project,
        name=f"Call trace {TRACE_URL}",
    )
    kept_trace = Trace.objects.create(
        project=project,
        name=f"Regular trace {KEPT_TRACE_URL}",
    )

    root_attrs = {SIMULATION_MARK_KEY: str(call.id)}
    root_span = _ch_span(
        str(project.id),
        session_id,
        str(withheld_trace.id),
        span_id="span-root",
        name=f"Root span {ROOT_SPAN_URL}",
        start_time=START,
        attrs_string=root_attrs,
    )
    child_span = _ch_span(
        str(project.id),
        session_id,
        str(withheld_trace.id),
        span_id="span-child",
        parent_span_id="span-root",
        name=f"Child span {CHILD_SPAN_URL}",
        start_time=START + timedelta(seconds=1),
    )
    kept_span = _ch_span(
        str(project.id),
        session_id,
        str(kept_trace.id),
        span_id="span-kept",
        name=f"Regular span {KEPT_SPAN_URL}",
        start_time=START + timedelta(seconds=2),
    )

    harness["seed_session"](
        session_id=session_id,
        display_name=f"Session {SESSION_URL}",
        trace_ids=[str(withheld_trace.id), str(kept_trace.id)],
        spans=[root_span, child_span, kept_span],
        evidence_spans_by_trace={
            str(withheld_trace.id): [(root_attrs, {}), ({}, {})],
            str(kept_trace.id): [({}, {})],
        },
    )

    response = harness["post"](session_id)

    assert response.status_code == 200, response.data
    harness["run_eval"].assert_called_once()
    ctx = harness["run_eval"].call_args.kwargs["session_context"]
    assert ctx is not None
    assert SESSION_URL not in ctx["name"]
    assert "://" not in ctx["name"]
    assert "Session" in ctx["name"]

    by_id = {entry["id"]: entry for entry in ctx["traces"]}
    withheld_entry = by_id[str(withheld_trace.id)]
    assert TRACE_URL not in withheld_entry["name"]
    assert "://" not in withheld_entry["name"]
    assert "Call trace" in withheld_entry["name"]
    for span_entry in withheld_entry["spans"]:
        assert "://" not in span_entry["name"]
    assert [s["id"] for s in withheld_entry["spans"]] == ["span-root", "span-child"]

    # An unlinked trace in the same session keeps its stored trace and span names.
    kept_entry = by_id[str(kept_trace.id)]
    assert kept_entry["name"] == f"Regular trace {KEPT_TRACE_URL}"
    assert kept_entry["spans"][0]["name"] == f"Regular span {KEPT_SPAN_URL}"


@pytest.mark.parametrize("level", RECORDING_LEVELS)
def test_session_context_keeps_trace_and_span_names_when_run_keeps_recordings(
    harness, organization, workspace, project, set_artifact_level, level
):
    call = _create_call(organization, workspace)
    set_artifact_level(level)

    session_id = str(uuid.uuid4())
    trace = Trace.objects.create(
        project=project,
        name=f"Call trace {TRACE_URL}",
    )
    root_attrs = {SIMULATION_MARK_KEY: str(call.id)}
    root_span = _ch_span(
        str(project.id),
        session_id,
        str(trace.id),
        span_id="span-root",
        name=f"Root span {ROOT_SPAN_URL}",
        attrs_string=root_attrs,
    )

    harness["seed_session"](
        session_id=session_id,
        display_name=f"Session {SESSION_URL}",
        trace_ids=[str(trace.id)],
        spans=[root_span],
        evidence_spans_by_trace={str(trace.id): [(root_attrs, {})]},
    )

    response = harness["post"](session_id)

    assert response.status_code == 200, response.data
    ctx = harness["run_eval"].call_args.kwargs["session_context"]
    assert ctx["name"] == f"Session {SESSION_URL}"
    assert ctx["traces"][0]["name"] == f"Call trace {TRACE_URL}"
    assert ctx["traces"][0]["spans"][0]["name"] == f"Root span {ROOT_SPAN_URL}"


@pytest.mark.parametrize(
    "case",
    [
        "superseded-row-no-runs",
        "trace-row-metadata-link",
        "collector-only-unresolved-call-id",
    ],
)
def test_session_context_gates_names_from_older_rows_and_trace_metadata(
    harness, organization, workspace, project, set_artifact_level, case
):
    session_id = str(uuid.uuid4())
    if case == "superseded-row-no-runs":
        # Organization has zero simulation runs; latest served span carries no
        # mark or link, while an older/deleted physical row carries the mark.
        trace = Trace.objects.create(
            project=project,
            name=f"Call trace {TRACE_URL}",
        )
        trace_id = str(trace.id)
        served_span = _ch_span(
            str(project.id),
            session_id,
            trace_id,
            span_id="span-latest",
            name=f"Latest span {ROOT_SPAN_URL}",
        )
        evidence = {trace_id: [({}, {}), ({RESOURCE_MARK_KEY: "simulate"}, {})]}
    elif case == "trace-row-metadata-link":
        # Live span carries no link; only the Postgres Trace row's metadata
        # links the call whose run keeps no recordings.
        call = _create_call(organization, workspace)
        set_artifact_level("traces")
        trace = Trace.objects.create(
            project=project,
            name=f"Metadata trace {TRACE_URL}",
            metadata={SIMULATION_MARK_KEY: str(call.id)},
        )
        trace_id = str(trace.id)
        served_span = _ch_span(
            str(project.id),
            session_id,
            trace_id,
            span_id="span-plain",
            name=f"Plain span {ROOT_SPAN_URL}",
        )
        evidence = {trace_id: [({}, {})]}
    else:
        # Collector-only trace (no PG Trace row): trace name comes from the
        # root span's name, and the span names an unresolved call id.
        trace_id = str(uuid.uuid4())
        unknown_link = {SIMULATION_MARK_KEY: str(uuid.uuid4())}
        served_span = _ch_span(
            str(project.id),
            session_id,
            trace_id,
            span_id="span-collector",
            name=f"Collector root {ROOT_SPAN_URL}",
            attrs_string=unknown_link,
        )
        evidence = {trace_id: [(unknown_link, {})]}

    harness["seed_session"](
        session_id=session_id,
        display_name=f"Session {SESSION_URL}",
        trace_ids=[trace_id],
        spans=[served_span],
        evidence_spans_by_trace=evidence,
    )

    response = harness["post"](session_id)

    assert response.status_code == 200, response.data
    ctx = harness["run_eval"].call_args.kwargs["session_context"]
    assert ctx is not None
    assert "://" not in ctx["name"]
    (trace_entry,) = ctx["traces"]
    assert "://" not in trace_entry["name"]
    assert "://" not in trace_entry["spans"][0]["name"]


@pytest.mark.parametrize(
    ("failure_mode", "expected_error_type"),
    [
        ("evidence-read-unavailable", "TraceEvidenceUnavailable"),
        ("session-lookup-failure", "RuntimeError"),
    ],
)
def test_session_context_fails_closed_and_logs_error_type_only(
    harness, project, monkeypatch, failure_mode, expected_error_type
):
    session_id = str(uuid.uuid4())
    sentinel = f"synthetic-session-err-{uuid.uuid4().hex[:8]}"
    trace = Trace.objects.create(
        project=project,
        name=f"Call trace {TRACE_URL}",
    )
    span = _ch_span(
        str(project.id),
        session_id,
        str(trace.id),
        span_id="span-1",
        name=f"Root span {ROOT_SPAN_URL}",
    )
    harness["seed_session"](
        session_id=session_id,
        display_name=f"Session {SESSION_URL}",
        trace_ids=[str(trace.id)],
        spans=[span],
        evidence_spans_by_trace={str(trace.id): [({}, {})]},
    )

    if failure_mode == "evidence-read-unavailable":
        monkeypatch.setattr(
            "tracer.services.simulation_recordings.evidence_execute",
            Mock(side_effect=RuntimeError(sentinel)),
        )
    else:
        monkeypatch.setattr(
            "tracer.services.clickhouse.v2.trace_session_dict_reader."
            "resolve_session_fields",
            Mock(side_effect=RuntimeError(sentinel)),
        )

    with capture_logs() as logs:
        response = harness["post"](session_id)

    assert response.status_code == 200, response.data
    harness["run_eval"].assert_called_once()
    assert harness["run_eval"].call_args.kwargs["session_context"] is None
    assert sentinel not in repr(logs)
    assert "Failed to fetch session" not in repr(logs)
    warning = _only_event(logs, SESSION_UNAVAILABLE_EVENT)
    assert warning["error_type"] == expected_error_type
    assert warning["log_level"] == "warning"
    assert not [e for e in logs if e.get("exc_info")]


def test_collector_only_session_path(harness, project, monkeypatch, settings):
    from tracer.models.trace import Trace
    from tracer.services.clickhouse.v2 import eval_loader

    settings.EVAL_SPAN_READ_SOURCE = "postgres"
    sid, tid = str(uuid.uuid4()), uuid.uuid4().hex
    harness["seed_session"](
        session_id=sid,
        display_name="CH session",
        trace_ids=[tid],
        spans=[],
        evidence_spans_by_trace={},
    )

    def load(trace_id, *, project_id, reader):
        assert eval_loader._read_source() == "clickhouse"
        assert str(project_id) == str(project.pk)
        return Trace(id=trace_id, project=project, name="from collector")

    monkeypatch.setattr(eval_loader, "get_trace", load)
    response = harness["post"](sid, mapping_paths={"output": "traces.0.name"})
    assert response.status_code == 200, response.data
    assert "from collector" in str(harness["run_eval"].call_args)
    assert eval_loader._read_source() == "postgres"
