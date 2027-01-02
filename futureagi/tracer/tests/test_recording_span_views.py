"""Recording rules on ObservationSpanView read/echo surfaces outside trace detail.

Covers:
1. ``ObservationSpanView.retrieve_loading`` (Postgres span + children evals,
   including Postgres-only child spans carrying a simulation mark loaded via parent)
2. ``ObservationSpanView.list`` (inherited Postgres span list, including Postgres
   trace-row metadata links)
3. ``ObservationSpanView.update`` / ``partial_update`` (PUT/PATCH echoed body)
4. ``ObservationSpanView.list_spans`` (non-Observe ClickHouse list, including
   ``has_resource_mark`` trigger from content rows)
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from django.core.cache import cache
from rest_framework import status

from model_hub.models.ai_model import AIModel
from model_hub.tests.test_eval_playground_call_recording_gate import (
    RECORDING_URL,
    evidence_execute_for,
)
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.models.trace import Trace
from tracer.services import simulation_recordings
from tracer.services.simulation_recordings import (
    TraceEvidenceUnavailable,
    recording_resource_marks,
)
from tracer.tests.test_recording_base_verdicts import RUN_TEST_ID_KEY
from tracer.tests.test_recording_trace_detail_parity import (
    NO_RECORDINGS,
    RECORDINGS,
    _marked,
    _run,
)
from tracer.tests.test_simulation_call_recordings import linked_attributes, linked_call
from tracer.views import observation_span as span_views

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

OTHER_URL = "https://cdn.example.invalid/recording/audio-clip.mp3"


@pytest.fixture(autouse=True)
def _fresh_cache():
    cache.clear()
    yield
    cache.clear()


def _evidence_execute(spans_by_trace: dict[str, list[tuple[Any, ...]]], sent=None):
    """Evidence executor handling size probe, resource-mark probe, and evidence read."""
    base = evidence_execute_for(spans_by_trace, sent=sent)

    def execute(sql, params, settings, timeout_ms):
        if "AS ev_resource_mark" in sql:
            if sent is not None:
                sent.append((sql, params, settings, timeout_ms))
            rows = []
            for project_id, trace_id in params["ev_pairs"]:
                spans = spans_by_trace.get(trace_id) or ()
                marked = any(
                    bool(recording_resource_marks(span[2]))
                    for span in spans
                    if len(span) >= 3 and span[2]
                )
                if marked:
                    rows.append(
                        {
                            "ev_project_id": project_id,
                            "ev_trace_id": trace_id,
                            "ev_resource_mark": 1,
                        }
                    )
            return rows
        return base(sql, params, settings, timeout_ms)

    return execute


def _make_project_version(organization, workspace, *, eval_config=None):
    project = Project.objects.create(
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        name=f"proj-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        trace_type="experiment",
    )
    eval_tags = []
    if eval_config is not None:
        eval_tags = [
            {
                "custom_eval_config_id": str(eval_config.id),
                "value": "llm",
                "type": "OBSERVATION_SPAN_TYPE",
            }
        ]
    version = ProjectVersion.objects.create(
        project=project,
        name="Run 1",
        version="v1",
        eval_tags=eval_tags,
    )
    return project, version


def _make_eval_config(project, eval_template):
    return CustomEvalConfig.objects.create(
        name="recording_check",
        project=project,
        eval_template=eval_template,
        config={},
        mapping={},
        filters={},
    )


def _span_payload_fields(attrs=None, metadata=None, resource_attrs=None):
    return {
        "id": f"span_{uuid.uuid4().hex[:16]}",
        "input": {"audio": RECORDING_URL, "prompt": "hello"},
        "output": {"reply": f"see {RECORDING_URL}", "clip": OTHER_URL},
        "span_attributes": dict(
            attrs or {"recording_url": RECORDING_URL, "note": "ok"}
        ),
        "metadata": dict(metadata or {"recording": RECORDING_URL}),
        "resource_attributes": dict(resource_attrs or {}),
        "span_events": [{"name": "evt", "attributes": {"url": RECORDING_URL}}],
    }


def _blob(data) -> str:
    return json.dumps(data, default=str)


# --- 1. retrieve_loading -------------------------------------------------------


def test_retrieve_loading_withholds_withheld_trace_and_keeps_kept_trace(
    auth_client, organization, workspace, eval_template, monkeypatch
):
    withheld_call = linked_call(organization, workspace, NO_RECORDINGS)
    kept_call = linked_call(organization, workspace, RECORDINGS)

    project = Project.objects.create(
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        name=f"proj-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        trace_type="experiment",
    )
    eval_cfg = _make_eval_config(project, eval_template)
    version = ProjectVersion.objects.create(
        project=project,
        name="Run 1",
        version="v1",
        eval_tags=[
            {
                "custom_eval_config_id": str(eval_cfg.id),
                "value": "llm",
                "type": "OBSERVATION_SPAN_TYPE",
            }
        ],
    )

    withheld_trace = Trace.objects.create(
        project=project,
        project_version=version,
        name="withheld-trace",
    )
    kept_trace = Trace.objects.create(
        project=project,
        project_version=version,
        name="kept-trace",
    )
    w_span = ObservationSpan.objects.create(
        trace=withheld_trace,
        project=project,
        project_version=version,
        observation_type="llm",
        name="root",
        **_span_payload_fields(),
    )
    k_span = ObservationSpan.objects.create(
        trace=kept_trace,
        project=project,
        project_version=version,
        observation_type="llm",
        name="root",
        **_span_payload_fields(),
    )
    for span in (w_span, k_span):
        EvalLogger.objects.create(
            observation_span=span,
            trace=span.trace,
            custom_eval_config=eval_cfg,
            output_float=1.0,
            eval_explanation=f"Audio reviewed at {RECORDING_URL}",
        )

    # Link lives only on an earlier stored version in ClickHouse.
    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        _evidence_execute(
            {
                str(withheld_trace.id): [(linked_attributes(withheld_call.id), {})],
                str(kept_trace.id): [(linked_attributes(kept_call.id), {})],
            }
        ),
    )

    w_resp = auth_client.get(
        "/tracer/observation-span/retrieve_loading/",
        {"observation_span_id": str(w_span.id)},
    )
    assert w_resp.status_code == status.HTTP_200_OK, w_resp.data
    assert RECORDING_URL not in _blob(w_resp.data)
    assert OTHER_URL not in _blob(w_resp.data)

    k_resp = auth_client.get(
        "/tracer/observation-span/retrieve_loading/",
        {"observation_span_id": str(k_span.id)},
    )
    assert k_resp.status_code == status.HTTP_200_OK, k_resp.data
    assert RECORDING_URL in _blob(k_resp.data["result"]["observation_span"])
    assert RECORDING_URL in _blob(k_resp.data["result"]["evals_metrics"])


def test_retrieve_loading_withholds_marked_postgres_only_child_loaded_via_parent(
    auth_client, organization, workspace, eval_template, monkeypatch
):
    unkept_run, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)
    project = Project.objects.create(
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        name=f"proj-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        trace_type="experiment",
    )
    eval_cfg = _make_eval_config(project, eval_template)
    version = ProjectVersion.objects.create(
        project=project,
        name="Run 1",
        version="v1",
        eval_tags=[
            {
                "custom_eval_config_id": str(eval_cfg.id),
                "value": "llm",
                "type": "OBSERVATION_SPAN_TYPE",
            }
        ],
    )
    trace = Trace.objects.create(
        project=project,
        project_version=version,
        name="child-mark-trace",
    )
    parent = ObservationSpan.objects.create(
        trace=trace,
        project=project,
        project_version=version,
        observation_type="chain",
        name="parent",
        **_span_payload_fields(),
    )
    child = ObservationSpan.objects.create(
        trace=trace,
        project=project,
        project_version=version,
        parent_span_id=str(parent.id),
        observation_type="llm",
        name="pg-only-child",
        **_span_payload_fields(
            resource_attrs=_marked({}, {RUN_TEST_ID_KEY: unkept_run.id})
        ),
    )
    EvalLogger.objects.create(
        observation_span=child,
        trace=trace,
        custom_eval_config=eval_cfg,
        output_float=1.0,
        eval_explanation=f"Child audio {RECORDING_URL}",
    )

    # Trace store holds only the unmarked parent; child exists only in Postgres.
    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        _evidence_execute({str(trace.id): [({"note": "unmarked"}, {})]}),
    )

    resp = auth_client.get(
        "/tracer/observation-span/retrieve_loading/",
        {"observation_span_id": str(parent.id)},
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    assert RECORDING_URL not in _blob(resp.data)
    assert OTHER_URL not in _blob(resp.data)


def test_retrieve_loading_fails_closed_503_when_evidence_unavailable(
    auth_client, organization, workspace, monkeypatch
):
    _run(organization, workspace, NO_RECORDINGS, calls=0)
    project, version = _make_project_version(organization, workspace)
    trace = Trace.objects.create(
        project=project,
        project_version=version,
        name="pg-only-trace",
    )
    span = ObservationSpan.objects.create(
        trace=trace,
        project=project,
        project_version=version,
        observation_type="llm",
        name="pg-only",
        **_span_payload_fields(),
    )

    def _boom(*args, **kwargs):
        raise RuntimeError("clickhouse down")

    monkeypatch.setattr(simulation_recordings, "evidence_execute", _boom)

    resp = auth_client.get(
        "/tracer/observation-span/retrieve_loading/",
        {"observation_span_id": str(span.id)},
    )
    assert resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert RECORDING_URL not in _blob(resp.data)

    # A trace ClickHouse holds no row of is served, with no URL at all: a retry
    # cannot bring the row back where its mirror write was lost.
    monkeypatch.setattr(
        simulation_recordings, "evidence_execute", _evidence_execute({})
    )
    resp = auth_client.get(
        "/tracer/observation-span/retrieve_loading/",
        {"observation_span_id": str(span.id)},
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    assert "pg-only" in _blob(resp.data)
    assert RECORDING_URL not in _blob(resp.data)
    assert OTHER_URL not in _blob(resp.data)


# --- 2. Inherited list (GET /tracer/observation-span/) -------------------------


def test_postgres_span_list_withholds_withheld_and_trace_row_linked_and_keeps_kept(
    auth_client, organization, workspace, monkeypatch
):
    withheld_call = linked_call(organization, workspace, NO_RECORDINGS)
    kept_call = linked_call(organization, workspace, RECORDINGS)
    project = Project.objects.create(
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        name=f"proj-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        trace_type="observe",
    )

    t_withheld = Trace.objects.create(project=project, name="t-withheld")
    t_trace_meta = Trace.objects.create(
        project=project,
        name="t-trace-meta",
        metadata={"fi.simulator.call_execution_id": str(withheld_call.id)},
    )
    t_kept = Trace.objects.create(project=project, name="t-kept")

    s_withheld = ObservationSpan.objects.create(
        trace=t_withheld,
        project=project,
        observation_type="llm",
        name="withheld",
        **_span_payload_fields(),
    )
    s_trace_meta = ObservationSpan.objects.create(
        trace=t_trace_meta,
        project=project,
        observation_type="llm",
        name="trace-meta",
        **_span_payload_fields(),
    )
    s_kept = ObservationSpan.objects.create(
        trace=t_kept,
        project=project,
        observation_type="llm",
        name="kept",
        **_span_payload_fields(),
    )

    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        _evidence_execute(
            {
                str(t_withheld.id): [(linked_attributes(withheld_call.id), {})],
                str(t_trace_meta.id): [({"plain": "span"}, {})],
                str(t_kept.id): [(linked_attributes(kept_call.id), {})],
            }
        ),
    )

    resp = auth_client.get("/tracer/observation-span/", {"project_id": str(project.id)})
    assert resp.status_code == status.HTTP_200_OK, resp.data
    rows = resp.data.get("results") if isinstance(resp.data, dict) else resp.data
    by_id = {str(r["id"]): r for r in rows}

    assert RECORDING_URL not in _blob(by_id[str(s_withheld.id)])
    assert OTHER_URL not in _blob(by_id[str(s_withheld.id)])
    assert RECORDING_URL not in _blob(by_id[str(s_trace_meta.id)])
    assert OTHER_URL not in _blob(by_id[str(s_trace_meta.id)])
    assert RECORDING_URL in _blob(by_id[str(s_kept.id)])


def test_postgres_span_list_fails_closed_503_on_evidence_error(
    auth_client, organization, workspace, monkeypatch
):
    _run(organization, workspace, NO_RECORDINGS, calls=0)
    project = Project.objects.create(
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        name=f"proj-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        trace_type="observe",
    )
    trace = Trace.objects.create(project=project, name="t-err")
    ObservationSpan.objects.create(
        trace=trace,
        project=project,
        observation_type="llm",
        name="s",
        **_span_payload_fields(),
    )

    def _boom(*args, **kwargs):
        raise RuntimeError("clickhouse down")

    monkeypatch.setattr(simulation_recordings, "evidence_execute", _boom)

    resp = auth_client.get("/tracer/observation-span/", {"project_id": str(project.id)})
    assert resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert RECORDING_URL not in _blob(resp.data)

    # A trace ClickHouse holds no row of is served, with no URL at all.
    monkeypatch.setattr(
        simulation_recordings, "evidence_execute", _evidence_execute({})
    )
    resp = auth_client.get("/tracer/observation-span/", {"project_id": str(project.id)})
    assert resp.status_code == status.HTTP_200_OK, resp.data
    rows = resp.data.get("results") if isinstance(resp.data, dict) else resp.data
    assert [row["name"] for row in rows] == ["s"]
    assert RECORDING_URL not in _blob(rows)
    assert OTHER_URL not in _blob(rows)


# --- 3. update / partial_update (PUT/PATCH /tracer/observation-span/{id}/) -----


def test_patch_and_put_span_echo_respects_recording_rules(
    auth_client, organization, workspace, monkeypatch
):
    withheld_call = linked_call(organization, workspace, NO_RECORDINGS)
    kept_call = linked_call(organization, workspace, RECORDINGS)
    project = Project.objects.create(
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        name=f"proj-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        trace_type="observe",
    )
    t_withheld = Trace.objects.create(project=project, name="t-w")
    t_kept = Trace.objects.create(project=project, name="t-k")
    s_withheld = ObservationSpan.objects.create(
        trace=t_withheld,
        project=project,
        observation_type="llm",
        name="w",
        **_span_payload_fields(),
    )
    s_kept = ObservationSpan.objects.create(
        trace=t_kept,
        project=project,
        observation_type="llm",
        name="k",
        **_span_payload_fields(),
    )

    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        _evidence_execute(
            {
                str(t_withheld.id): [(linked_attributes(withheld_call.id), {})],
                str(t_kept.id): [(linked_attributes(kept_call.id), {})],
            }
        ),
    )

    patch_w = auth_client.patch(
        f"/tracer/observation-span/{s_withheld.id}/", {}, format="json"
    )
    assert patch_w.status_code == status.HTTP_200_OK, patch_w.data
    assert RECORDING_URL not in _blob(patch_w.data)
    assert OTHER_URL not in _blob(patch_w.data)

    put_w = auth_client.put(
        f"/tracer/observation-span/{s_withheld.id}/",
        {
            "project": str(project.id),
            "trace": str(t_withheld.id),
            "name": "w2",
            "observation_type": "llm",
            "service_name": "app",
        },
        format="json",
    )
    assert put_w.status_code == status.HTTP_200_OK, put_w.data
    assert RECORDING_URL not in _blob(put_w.data)
    assert OTHER_URL not in _blob(put_w.data)

    patch_k = auth_client.patch(
        f"/tracer/observation-span/{s_kept.id}/", {}, format="json"
    )
    assert patch_k.status_code == status.HTTP_200_OK, patch_k.data
    assert RECORDING_URL in _blob(patch_k.data)


def test_patch_span_of_a_trace_clickhouse_holds_no_row_of(
    auth_client, organization, workspace, monkeypatch
):
    _run(organization, workspace, NO_RECORDINGS, calls=0)
    project = Project.objects.create(
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        name=f"proj-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        trace_type="observe",
    )
    trace = Trace.objects.create(project=project, name="t-unavail")
    span = ObservationSpan.objects.create(
        trace=trace,
        project=project,
        observation_type="llm",
        name="w",
        **_span_payload_fields(),
    )

    monkeypatch.setattr(
        simulation_recordings, "evidence_execute", _evidence_execute({})
    )

    # A plain edit is saved and echoed with no URL at all.
    resp = auth_client.patch(
        f"/tracer/observation-span/{span.id}/", {"name": "renamed"}, format="json"
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    assert resp.data["name"] == "renamed"
    assert RECORDING_URL not in _blob(resp.data)
    assert OTHER_URL not in _blob(resp.data)
    span.refresh_from_db()
    assert span.name == "renamed"
    assert span.span_attributes["recording_url"] == RECORDING_URL

    # Dropping metadata could drop a link, so it still waits for a verdict.
    resp = auth_client.patch(
        f"/tracer/observation-span/{span.id}/", {"metadata": {}}, format="json"
    )
    assert resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, resp.data
    assert RECORDING_URL not in _blob(resp.data)
    span.refresh_from_db()
    assert span.metadata == {"recording": RECORDING_URL}


def test_patch_span_saved_before_the_evidence_fails_is_not_answered_with_an_error(
    auth_client, organization, workspace, monkeypatch
):
    _run(organization, workspace, NO_RECORDINGS, calls=0)
    project = Project.objects.create(
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        name=f"proj-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        trace_type="observe",
    )
    trace = Trace.objects.create(project=project, name="t-late-failure")
    span = ObservationSpan.objects.create(
        trace=trace,
        project=project,
        observation_type="llm",
        name="original-name",
        **_span_payload_fields(),
    )
    readable = _evidence_execute({str(trace.id): [({"note": "unmarked"}, {})]})

    def fails_once_saved(*args, **kwargs):
        if ObservationSpan.no_workspace_objects.get(id=span.id).name == "renamed":
            raise RuntimeError("clickhouse down")
        return readable(*args, **kwargs)

    # The memo answers the second read of a request; without it, both ask.
    monkeypatch.setattr(
        simulation_recordings, "request_recording_memo", lambda request: {}
    )
    monkeypatch.setattr(simulation_recordings, "evidence_execute", fails_once_saved)

    resp = auth_client.patch(
        f"/tracer/observation-span/{span.id}/", {"name": "renamed"}, format="json"
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    assert resp.data["name"] == "renamed"
    assert RECORDING_URL not in _blob(resp.data)
    assert OTHER_URL not in _blob(resp.data)
    span.refresh_from_db()
    assert span.name == "renamed"


# --- 4. non-Observe list_spans -------------------------------------------------


class _FakeListSpansAnalytics:
    def __init__(self, page_rows, content_rows):
        self.page_rows = page_rows
        self.content_rows = content_rows

    def get_eval_config_ids_with_data_ch(self, *args, **kwargs):
        return []

    def execute_ch_query(self, query, params=None, timeout_ms=None, **kwargs):
        sql = str(query)
        if "COUNT(" in sql.upper() and " AS total" in sql:
            return SimpleNamespace(data=[{"total": len(self.page_rows)}])
        if "has_resource_mark" in sql or "attributes_extra" in sql:
            return SimpleNamespace(data=[dict(r) for r in self.content_rows])
        return SimpleNamespace(data=[dict(r) for r in self.page_rows])


def _ch_list_rows(project_id, trace_id, span_id, *, has_resource_mark=0):
    now = datetime.now(UTC)
    page_row = {
        "project_id": project_id,
        "trace_id": trace_id,
        "id": span_id,
        "start_time": now,
        "observation_type": "llm",
        "service_name": "app",
        "name": "llm-step",
        "status": "OK",
    }
    content_row = {
        "project_id": project_id,
        "trace_id": trace_id,
        "id": span_id,
        "start_time": now,
        "observation_type": "llm",
        "service_name": "app",
        "input": json.dumps({"audio": RECORDING_URL}),
        "output": json.dumps({"clip": OTHER_URL, "audio": RECORDING_URL}),
        "metadata": "{}",
        "attributes_extra": json.dumps({"note": "ok"}),
        "attrs_string": {},
        "attrs_number": {},
        "attrs_bool": {},
        "has_resource_mark": has_resource_mark,
    }
    return page_row, content_row


def test_list_spans_non_observe_withholds_and_triggers_on_has_resource_mark(
    auth_client, organization, workspace, monkeypatch
):
    unkept_run, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)
    kept_run, _ = _run(organization, workspace, RECORDINGS, calls=0)
    project, version = _make_project_version(organization, workspace)
    pid = str(project.id)
    w_trace, k_trace = str(uuid.uuid4()), str(uuid.uuid4())
    w_page, w_content = _ch_list_rows(pid, w_trace, "span-w", has_resource_mark=1)
    k_page, k_content = _ch_list_rows(pid, k_trace, "span-k", has_resource_mark=1)

    monkeypatch.setattr(
        span_views,
        "V2AnalyticsQueryService",
        lambda: _FakeListSpansAnalytics([w_page, k_page], [w_content, k_content]),
    )
    # Force organization_has_calls=False so only has_resource_mark triggers the read.
    monkeypatch.setattr(
        "simulate.utils.recording_visibility.organization_has_calls",
        lambda org, memo=None: False,
    )
    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        _evidence_execute(
            {
                w_trace: [
                    (
                        {},
                        {},
                        _marked({}, {RUN_TEST_ID_KEY: unkept_run.id}),
                    )
                ],
                k_trace: [
                    (
                        {},
                        {},
                        _marked({}, {RUN_TEST_ID_KEY: kept_run.id}),
                    )
                ],
            }
        ),
    )

    resp = auth_client.post(
        "/tracer/observation-span/list_spans/",
        {"project_version_id": str(version.id), "page_number": 0, "page_size": 30},
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    table = {row["span_id"]: row for row in resp.data["result"]["table"]}
    assert RECORDING_URL not in _blob(table["span-w"])
    assert OTHER_URL not in _blob(table["span-w"])
    assert RECORDING_URL in _blob(table["span-k"])


def test_list_spans_non_observe_fails_closed_503_on_evidence_unavailable(
    auth_client, organization, workspace, monkeypatch
):
    _run(organization, workspace, NO_RECORDINGS, calls=0)
    project, version = _make_project_version(organization, workspace)
    pid = str(project.id)
    trace_id = str(uuid.uuid4())
    p_row, c_row = _ch_list_rows(pid, trace_id, "span-err", has_resource_mark=1)

    monkeypatch.setattr(
        span_views,
        "V2AnalyticsQueryService",
        lambda: _FakeListSpansAnalytics([p_row], [c_row]),
    )

    def _boom(*args, **kwargs):
        raise TraceEvidenceUnavailable("unavailable")

    monkeypatch.setattr(simulation_recordings, "read_trace_evidence", _boom)

    resp = auth_client.post(
        "/tracer/observation-span/list_spans/",
        {"project_version_id": str(version.id), "page_number": 0, "page_size": 30},
        format="json",
    )
    assert resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert RECORDING_URL not in _blob(resp.data)


# --- 5. Round-2 hardening: update pre-gate & Postgres-only sibling marks -------


def test_patch_withheld_span_refuses_trace_reparenting_and_metadata_wipe(
    auth_client, organization, workspace, monkeypatch
):
    withheld_call = linked_call(organization, workspace, NO_RECORDINGS)
    project = Project.objects.create(
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        name=f"proj-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        trace_type="observe",
    )
    withheld_trace = Trace.objects.create(project=project, name="t-withheld")
    clean_trace = Trace.objects.create(project=project, name="t-clean")
    meta_trace = Trace.objects.create(project=project, name="t-meta-link")

    w_span = ObservationSpan.objects.create(
        trace=withheld_trace,
        project=project,
        observation_type="llm",
        name="withheld-span",
        **_span_payload_fields(),
    )
    m_span = ObservationSpan.objects.create(
        trace=meta_trace,
        project=project,
        observation_type="llm",
        name="meta-linked-span",
        **_span_payload_fields(
            metadata={
                "fi.simulator.call_execution_id": str(withheld_call.id),
                "recording": RECORDING_URL,
            }
        ),
    )

    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        _evidence_execute(
            {
                str(withheld_trace.id): [(linked_attributes(withheld_call.id), {})],
                str(clean_trace.id): [({"plain": "span"}, {})],
                str(meta_trace.id): [({"plain": "span"}, {})],
            }
        ),
    )

    reparent_resp = auth_client.patch(
        f"/tracer/observation-span/{w_span.id}/",
        {"trace": str(clean_trace.id)},
        format="json",
    )
    assert reparent_resp.status_code == status.HTTP_400_BAD_REQUEST, reparent_resp.data
    assert RECORDING_URL not in _blob(reparent_resp.data)
    w_span.refresh_from_db()
    assert w_span.trace_id == withheld_trace.id

    wipe_resp = auth_client.patch(
        f"/tracer/observation-span/{m_span.id}/",
        {"metadata": {}},
        format="json",
    )
    assert wipe_resp.status_code == status.HTTP_400_BAD_REQUEST, wipe_resp.data
    assert RECORDING_URL not in _blob(wipe_resp.data)
    m_span.refresh_from_db()
    assert m_span.metadata["fi.simulator.call_execution_id"] == str(withheld_call.id)


def test_patch_span_does_not_commit_write_on_503(
    auth_client, organization, workspace, monkeypatch
):
    _run(organization, workspace, NO_RECORDINGS, calls=0)
    project = Project.objects.create(
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        name=f"proj-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        trace_type="observe",
    )
    trace = Trace.objects.create(project=project, name="t-503")
    span = ObservationSpan.objects.create(
        trace=trace,
        project=project,
        observation_type="llm",
        name="original-name",
        **_span_payload_fields(),
    )

    def _boom(*args, **kwargs):
        raise RuntimeError("clickhouse down")

    monkeypatch.setattr(simulation_recordings, "evidence_execute", _boom)

    resp = auth_client.patch(
        f"/tracer/observation-span/{span.id}/",
        {"name": "mutated-name"},
        format="json",
    )
    assert resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, resp.data
    assert RECORDING_URL not in _blob(resp.data)
    span.refresh_from_db()
    assert span.name == "original-name"


def test_retrieve_loading_unmarked_child_withholds_when_pg_only_sibling_is_marked(
    auth_client, organization, workspace, eval_template, monkeypatch
):
    unkept_run, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)
    project = Project.objects.create(
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        name=f"proj-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        trace_type="experiment",
    )
    eval_cfg = _make_eval_config(project, eval_template)
    version = ProjectVersion.objects.create(
        project=project,
        name="Run 1",
        version="v1",
        eval_tags=[
            {
                "custom_eval_config_id": str(eval_cfg.id),
                "value": "llm",
                "type": "OBSERVATION_SPAN_TYPE",
            }
        ],
    )
    trace = Trace.objects.create(
        project=project,
        project_version=version,
        name="sibling-mark-trace",
    )
    parent = ObservationSpan.objects.create(
        trace=trace,
        project=project,
        project_version=version,
        observation_type="chain",
        name="parent",
        **_span_payload_fields(),
    )
    unmarked_child = ObservationSpan.objects.create(
        trace=trace,
        project=project,
        project_version=version,
        parent_span_id=str(parent.id),
        observation_type="llm",
        name="unmarked-child",
        **_span_payload_fields(),
    )
    ObservationSpan.objects.create(
        trace=trace,
        project=project,
        project_version=version,
        parent_span_id=str(parent.id),
        observation_type="llm",
        name="pg-only-marked-sibling",
        **_span_payload_fields(
            resource_attrs=_marked({}, {RUN_TEST_ID_KEY: unkept_run.id})
        ),
    )
    EvalLogger.objects.create(
        observation_span=unmarked_child,
        trace=trace,
        custom_eval_config=eval_cfg,
        output_float=1.0,
        eval_explanation=f"Sibling audio {RECORDING_URL}",
    )

    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        _evidence_execute({str(trace.id): [({"note": "unmarked"}, {})]}),
    )

    resp = auth_client.get(
        "/tracer/observation-span/retrieve_loading/",
        {"observation_span_id": str(unmarked_child.id)},
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    assert RECORDING_URL not in _blob(resp.data)
    assert OTHER_URL not in _blob(resp.data)


def test_patch_unmarked_parent_withholds_when_pg_only_child_is_marked(
    auth_client, organization, workspace, monkeypatch
):
    unkept_run, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)
    project = Project.objects.create(
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        name=f"proj-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        trace_type="observe",
    )
    trace = Trace.objects.create(project=project, name="patch-pg-child-trace")
    parent = ObservationSpan.objects.create(
        trace=trace,
        project=project,
        observation_type="chain",
        name="parent",
        **_span_payload_fields(),
    )
    ObservationSpan.objects.create(
        trace=trace,
        project=project,
        parent_span_id=str(parent.id),
        observation_type="llm",
        name="pg-only-marked-child",
        **_span_payload_fields(
            resource_attrs=_marked({}, {RUN_TEST_ID_KEY: unkept_run.id})
        ),
    )

    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        _evidence_execute({str(trace.id): [({"note": "unmarked"}, {})]}),
    )

    resp = auth_client.patch(
        f"/tracer/observation-span/{parent.id}/",
        {"name": "parent-renamed"},
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    assert resp.data["name"] == "parent-renamed"
    assert RECORDING_URL not in _blob(resp.data)
    assert OTHER_URL not in _blob(resp.data)


def test_postgres_span_list_single_row_page_withholds_when_off_page_pg_only_child_is_marked(
    auth_client, organization, workspace, monkeypatch
):
    unkept_run, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)
    project = Project.objects.create(
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        name=f"proj-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        trace_type="observe",
    )
    trace = Trace.objects.create(project=project, name="list-off-page-child-trace")
    now = datetime.now(UTC)
    parent = ObservationSpan.objects.create(
        trace=trace,
        project=project,
        observation_type="chain",
        name="parent-on-page",
        start_time=now,
        **_span_payload_fields(),
    )
    ObservationSpan.objects.create(
        trace=trace,
        project=project,
        parent_span_id=str(parent.id),
        observation_type="llm",
        name="marked-child-off-page",
        start_time=now - timedelta(seconds=5),
        **_span_payload_fields(
            resource_attrs=_marked({}, {RUN_TEST_ID_KEY: unkept_run.id})
        ),
    )

    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        _evidence_execute({str(trace.id): [({"note": "unmarked"}, {})]}),
    )

    resp = auth_client.get(
        "/tracer/observation-span/",
        {"project_id": str(project.id), "page_number": 0, "page_size": 1},
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    rows = resp.data.get("results") if isinstance(resp.data, dict) else resp.data
    assert [str(r["id"]) for r in rows] == [str(parent.id)]
    assert RECORDING_URL not in _blob(rows[0])
    assert OTHER_URL not in _blob(rows[0])


def test_postgres_span_reads_serve_no_url_for_a_trace_over_the_pg_sibling_row_cap(
    auth_client, organization, workspace, monkeypatch
):
    """Over the row bound a retry cannot help: the spans of that trace are
    served and can be edited, with no URL; the page's other traces are not
    affected."""
    project = Project.objects.create(
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        name=f"proj-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        trace_type="observe",
    )
    trace = Trace.objects.create(project=project, name="cap-trace")
    small_trace = Trace.objects.create(project=project, name="small-trace")
    now = datetime.now(UTC)
    span = ObservationSpan.objects.create(
        trace=trace,
        project=project,
        observation_type="chain",
        name="span-1",
        start_time=now,
        **_span_payload_fields(),
    )
    ObservationSpan.objects.create(
        trace=trace,
        project=project,
        observation_type="llm",
        name="span-2",
        start_time=now - timedelta(seconds=5),
        **_span_payload_fields(),
    )
    ObservationSpan.objects.create(
        trace=small_trace,
        project=project,
        observation_type="llm",
        name="small-span",
        start_time=now - timedelta(seconds=10),
        **_span_payload_fields(),
    )
    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        _evidence_execute(
            {
                str(trace.id): [({"note": "unmarked"}, {})],
                str(small_trace.id): [({"note": "unmarked"}, {})],
            }
        ),
    )

    def listed():
        resp = auth_client.get(
            "/tracer/observation-span/",
            {"project_id": str(project.id), "page_number": 0, "page_size": 10},
        )
        assert resp.status_code == status.HTTP_200_OK, resp.data
        rows = resp.data.get("results") if isinstance(resp.data, dict) else resp.data
        return {row["name"]: _blob(row) for row in rows}

    monkeypatch.setattr(span_views, "_PG_TRACE_SPAN_MARKS_ROW_CAP", 3)
    served = listed()
    assert set(served) == {"span-1", "span-2", "small-span"}
    assert all(RECORDING_URL in row for row in served.values())

    monkeypatch.setattr(span_views, "_PG_TRACE_SPAN_MARKS_ROW_CAP", 1)
    served = listed()
    assert set(served) == {"span-1", "span-2", "small-span"}
    assert RECORDING_URL in served["small-span"]
    for name in ("span-1", "span-2"):
        assert RECORDING_URL not in served[name]
        assert OTHER_URL not in served[name]

    resp = auth_client.patch(
        f"/tracer/observation-span/{span.id}/", {"name": "renamed"}, format="json"
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    assert resp.data["name"] == "renamed"
    assert RECORDING_URL not in _blob(resp.data)
    span.refresh_from_db()
    assert span.name == "renamed"
    assert span.span_attributes["recording_url"] == RECORDING_URL
