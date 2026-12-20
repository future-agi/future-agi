"""Regression tests for playground trace_context stored-row recording checks."""

import uuid
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from model_hub.tests.test_eval_playground_call_recording_gate import _create_call
from model_hub.utils.eval_playground_span_context import trace_context_for_run
from model_hub.views import separate_evals as playground
from tracer.models.project import Project

pytestmark = pytest.mark.django_db

RECORDING_URL = "https://recordings.example.test/call-123/combined.wav"
STEREO_URL = "https://recordings.example.test/call-123/stereo.wav"


def _evidence_execute_with_resource_probe(spans_by_trace, sent=None):
    """Stand in for simulation_recordings.evidence_execute including resource mark probes."""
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


@pytest.fixture
def project(organization, workspace):
    return Project.objects.create(
        name=f"playground-trace-evidence-{uuid.uuid4()}",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )


@pytest.fixture
def sim_call(organization, workspace):
    return _create_call(organization, workspace)


@pytest.fixture
def post_preview(auth_client, monkeypatch):
    template = SimpleNamespace(config={}, model=None)
    monkeypatch.setattr(
        playground, "_get_accessible_eval_template", lambda *a, **k: template
    )
    monkeypatch.setattr("tfc.ee_gates.turing_oss_gate_for_template", lambda *_: None)
    run_eval = Mock(
        return_value={
            "output": "Passed",
            "reason": "ok",
            "model": "",
            "metadata": {},
            "output_type": "Pass/Fail",
            "log_id": None,
        }
    )
    monkeypatch.setattr(playground, "run_eval_func", run_eval)
    template_id = str(uuid.uuid4())

    def invoke(trace_id):
        run_eval.reset_mock()
        response = auth_client.post(
            "/model-hub/eval-playground/",
            {
                "template_id": template_id,
                "trace_id": str(trace_id),
                "model": "",
                "config": {"data_injection": {"trace_context": True}},
            },
            format="json",
        )
        assert response.status_code == 200, response.data
        run_eval.assert_called_once()
        return run_eval.call_args.kwargs["trace_context"]

    return invoke


def _unlinked_span(project, trace_id):
    return SimpleNamespace(
        id=str(uuid.uuid4()),
        project_id=str(project.id),
        trace_id=str(trace_id),
        parent_span_id=None,
        name="child",
        observation_type="llm",
        input="hi",
        output="hello",
        span_attributes={"tts.voice": "alloy"},
        resource_attributes={},
        status="OK",
        status_message=None,
        model="gpt-4o",
        provider="openai",
        start_time=None,
        end_time=None,
        latency_ms=10,
        cost=0.0,
        prompt_tokens=1,
        completion_tokens=1,
        total_tokens=2,
        metadata={},
        tags=[],
    )


def _trace_row(project, url):
    return SimpleNamespace(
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


def test_superseded_row_withheld_call_redacts_trace_context(
    post_preview, project, sim_call, monkeypatch
):
    from tracer.services.simulation_visibility import SIMULATION_MARK_KEY

    monkeypatch.setattr(
        "simulate.services.harness_evals.harness_artifact_level",
        lambda run_test_id: "traces",
    )
    trace = _trace_row(project, RECORDING_URL)
    live_span = _unlinked_span(project, trace.id)
    monkeypatch.setattr(
        playground, "_playground_trace_and_spans", lambda *_: (trace, [live_span])
    )
    monkeypatch.setattr(playground, "_chspan_to_eval_playground_view", lambda s: s)
    monkeypatch.setattr(
        "tracer.services.simulation_recordings.evidence_execute",
        _evidence_execute_with_resource_probe(
            {
                str(trace.id): [
                    (live_span.span_attributes, live_span.metadata, {}),
                    # Superseded/deleted physical row holds the simulation call link.
                    ({SIMULATION_MARK_KEY: str(sim_call.id)}, {}, {}),
                ]
            }
        ),
    )

    trace_context = post_preview(trace.id)

    assert trace_context is not None
    assert RECORDING_URL not in str(trace_context)
    assert "://" not in str(trace_context)
    assert trace_context["metadata"]["note"] == "kept"
    assert trace_context["name"] == "Voice trace"
    assert trace_context["span_count"] == 1


def test_superseded_row_kept_call_preserves_trace_context_recording(
    post_preview, project, sim_call, monkeypatch
):
    from tracer.services.simulation_visibility import SIMULATION_MARK_KEY

    monkeypatch.setattr(
        "simulate.services.harness_evals.harness_artifact_level",
        lambda run_test_id: "full",
    )
    trace = _trace_row(project, RECORDING_URL)
    live_span = _unlinked_span(project, trace.id)
    monkeypatch.setattr(
        playground, "_playground_trace_and_spans", lambda *_: (trace, [live_span])
    )
    monkeypatch.setattr(playground, "_chspan_to_eval_playground_view", lambda s: s)
    monkeypatch.setattr(
        "tracer.services.simulation_recordings.evidence_execute",
        _evidence_execute_with_resource_probe(
            {
                str(trace.id): [
                    (live_span.span_attributes, live_span.metadata, {}),
                    ({SIMULATION_MARK_KEY: str(sim_call.id)}, {}, {}),
                ]
            }
        ),
    )

    trace_context = post_preview(trace.id)

    assert trace_context is not None
    assert trace_context["output"] == RECORDING_URL
    assert trace_context["metadata"]["audio"] == RECORDING_URL


def test_resource_only_mark_on_other_stored_row_withholds_without_org_calls(
    post_preview, project, monkeypatch
):
    from tracer.services.simulation_recordings import _MARK_ORIGIN, _MARK_PREFIX

    # Organization has zero simulation calls in Postgres; another stored row carries
    # a simulation mark solely in its resource attributes.
    trace = _trace_row(project, STEREO_URL)
    live_span = _unlinked_span(project, trace.id)
    sent: list = []
    monkeypatch.setattr(
        playground, "_playground_trace_and_spans", lambda *_: (trace, [live_span])
    )
    monkeypatch.setattr(playground, "_chspan_to_eval_playground_view", lambda s: s)
    monkeypatch.setattr(
        "tracer.services.simulation_recordings.evidence_execute",
        _evidence_execute_with_resource_probe(
            {
                str(trace.id): [
                    (live_span.span_attributes, live_span.metadata, {}),
                    ({}, {}, {_MARK_PREFIX + _MARK_ORIGIN: "simulation"}),
                ]
            },
            sent=sent,
        ),
    )

    trace_context = post_preview(trace.id)

    assert trace_context is not None
    assert STEREO_URL not in str(trace_context)
    assert "://" not in str(trace_context)
    assert trace_context["metadata"]["note"] == "kept"
    assert any("AS ev_resource_mark" in sql for sql, *_ in sent)


def test_trace_evidence_read_timeout_fails_closed(
    post_preview, project, sim_call, monkeypatch
):
    from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded

    trace = _trace_row(project, RECORDING_URL)
    live_span = _unlinked_span(project, trace.id)
    monkeypatch.setattr(
        playground, "_playground_trace_and_spans", lambda *_: (trace, [live_span])
    )
    monkeypatch.setattr(playground, "_chspan_to_eval_playground_view", lambda s: s)

    def unavailable(sql, params, settings, timeout_ms):
        raise ReadDeadlineExceeded("read deadline exceeded")

    monkeypatch.setattr(
        "tracer.services.simulation_recordings.evidence_execute", unavailable
    )

    trace_context = post_preview(trace.id)

    assert trace_context is None


def test_trace_over_evidence_bound_served_in_strict_mode(
    post_preview, project, sim_call, monkeypatch
):
    from tracer.services import simulation_recordings

    monkeypatch.setattr(
        "simulate.services.harness_evals.harness_artifact_level",
        lambda run_test_id: "full",
    )
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_MAX_ROWS", 1)
    trace = _trace_row(project, RECORDING_URL)
    live_span = _unlinked_span(project, trace.id)
    monkeypatch.setattr(
        playground, "_playground_trace_and_spans", lambda *_: (trace, [live_span])
    )
    monkeypatch.setattr(playground, "_chspan_to_eval_playground_view", lambda s: s)
    monkeypatch.setattr(
        "tracer.services.simulation_recordings.evidence_execute",
        _evidence_execute_with_resource_probe(
            {
                str(trace.id): [
                    (live_span.span_attributes, live_span.metadata, {}),
                    ({}, {}, {}),
                ]
            }
        ),
    )

    trace_context = post_preview(trace.id)

    assert trace_context is not None
    assert "://" not in str(trace_context)
    assert trace_context["metadata"]["note"] == "kept"
    assert trace_context["name"] == "Voice trace"


def test_trace_context_for_run_unknown_org_with_evidence_is_strict():
    from model_hub.utils.eval_playground_span_context import TraceSpanEvidence

    payload = {
        "name": "Voice trace",
        "metadata": {"audio": RECORDING_URL, "note": "kept"},
        "output": STEREO_URL,
    }
    evidence = TraceSpanEvidence(
        elements=(((), "", 1, (), 0, (), (), (), ""),),
    )

    served = trace_context_for_run(payload, [], None, span_evidence=evidence)

    assert "://" not in str(served)
    assert served["metadata"]["note"] == "kept"
