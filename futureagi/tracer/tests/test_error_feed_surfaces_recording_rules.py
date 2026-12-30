"""Recording visibility rules on Error Feed text surfaces.

Each remaining Error Feed text surface applies the same recording rules as the
trace detail across every stored version of each backing trace:

- root-cause text and deep-analysis text on
  ``GET /tracer/feed/issues/<cluster_id>/root-cause/?trace_id=<tid>``;
- sidebar evaluation ``output_str`` on
  ``GET /tracer/feed/issues/<cluster_id>/sidebar/``,
  ``GET /tracer/shared/<token>/sidebar/``, and
  ``GET /tracer/shared/<token>/``;
- Linear write paths: ``POST /tracer/feed/issues/<cluster_id>/create-linear-issue/``
  (evaluator reasoning gated by trace verdict; cached cluster RCA always served
  without URLs) and ``post_rca_comment_to_linked_issue`` (always served without
  URLs);
- Agent-fix issue plan & selector: ``GET /simulate/api/agent-fix-issues/plan/``
  and ``issue_rca`` (``rca_fix`` and ``rca_synthesis`` always served without
  URLs).

Where any backing trace has its recordings kept back, is missing from the trace
store, or ``organization`` is ``None``, the text is served in strict mode (no
URLs). Where an evidence read or recording lookup fails, signed-in API routes
return 503 (``service_unavailable``), Linear writes abort without calling Linear,
and public shared issue links fail closed.
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.test import override_settings
from django.utils import timezone
from rest_framework import status

from integrations.models.integration_connection import (
    ConnectionStatus,
    IntegrationConnection,
    IntegrationPlatform,
)
from model_hub.models.ai_model import AIModel
from model_hub.models.evals_metric import EvalTemplate
from model_hub.tests.test_eval_playground_call_recording_gate import (
    NO_RECORDING_LEVELS,
    RECORDING_LEVELS,
    RECORDING_URL,
    STEREO_URL,
    evidence_execute_for,
)
from simulate.selectors.agent_fix_issue import issue_rca
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger, EvalTargetType
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.models.trace_error_analysis import (
    ClusterSource,
    ErrorClusterTraces,
    TraceErrorAnalysis,
    TraceErrorDetail,
    TraceErrorGroup,
)
from tracer.queries import feed
from tracer.services import simulation_recordings
from tracer.services.trajectdb.span_reader import TraceUnit
from tracer.services.simulation_recordings import RecordingLookupUnavailable
from tracer.services.simulation_visibility import (
    RESOURCE_MARK_KEY,
    SIMULATION_MARK_KEY,
    SIMULATION_ORIGIN_VALUE,
)
from tracer.tests.test_simulation_call_recordings import linked_attributes, linked_call
from tracer.utils import feed as feed_service
from tracer.views.feed.linear_issue_view import _build_issue_description

pytestmark = pytest.mark.django_db

KEPT_LEVELS = (None, *RECORDING_LEVELS)
EXTRA_URL = "https://recordings.example.test/extra-evidence.wav"
ALL_TEXT_URLS = (RECORDING_URL, STEREO_URL, EXTRA_URL)
APP_BASE_URL = "https://app.futureagi.com"


class _NoClickHouse:
    """``get_reader()`` stand-in for non-evidence Error Feed reads."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __getattr__(self, _name):
        return lambda *args, **kwargs: None


def _members_without_ch(trace_ids, *_args, **_kwargs):
    return {str(tid): feed._CHTraceShim(str(tid), None) for tid in trace_ids}


@pytest.fixture
def no_clickhouse():
    with (
        patch.object(feed, "get_reader", lambda: _NoClickHouse()),
        patch.object(feed, "_resolve_member_traces", side_effect=_members_without_ch),
        patch.object(feed, "_get_root_spans_batch", return_value={}),
        patch.object(feed, "_get_trace_totals_batch", return_value={}),
        patch.object(feed, "_get_trace_costs_batch", return_value={}),
        patch.object(feed, "_ch_trace_preview", return_value=None),
        patch.object(feed, "_user_and_session_counts", return_value=({}, {})),
        patch.object(feed, "is_voice_project", return_value=False),
        patch.object(
            feed, "_fetch_pattern_summary", return_value=feed.PatternSummary()
        ),
        patch.object(feed, "_fetch_success_trace_pass_reel", return_value=[]),
        patch.object(feed, "_cluster_highlight_terms", return_value=[]),
        patch.object(feed, "_fetch_events_over_time_with_passing", return_value=[]),
        patch.object(feed, "_users_affected_in_window", return_value=0),
        patch.object(feed, "_project_scope_total", return_value=10),
    ):
        yield


@pytest.fixture
def error_feed_licensed():
    with patch("tfc.ee_gating.check_ee_feature", return_value=None) as gate:
        yield gate


def _make_project(organization, workspace, name="Feed Recording Project"):
    return Project.objects.create(
        name=f"{name} {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _make_cluster(
    project,
    *,
    rca_synthesis=None,
    rca_fix=None,
    rca_confidence=None,
    rca_evidence_trace_ids=None,
    external_issue_id=None,
    external_issue_url=None,
):
    now = timezone.now()
    return TraceErrorGroup.objects.create(
        project=project,
        cluster_id=f"E-REC-{uuid.uuid4().hex[:6]}",
        target_type="error_feed",
        source=ClusterSource.SCANNER,
        error_type="tool_failure",
        issue_group="Tool Failures",
        title="Voice tool call failed",
        first_seen=now - timedelta(days=1),
        last_seen=now,
        rca_synthesis=rca_synthesis,
        rca_fix=rca_fix,
        rca_confidence=rca_confidence,
        rca_evidence_trace_ids=rca_evidence_trace_ids or [],
        external_issue_id=external_issue_id,
        external_issue_url=external_issue_url,
    )


def _make_eval_config(project, organization, workspace, name="Audio Verdict"):
    template = EvalTemplate.objects.create(
        name=f"{name} template {uuid.uuid4().hex[:8]}",
        description="Evaluates voice response",
        organization=organization,
        workspace=workspace,
        config={"type": "pass_fail", "criteria": "Follows voice script"},
    )
    return CustomEvalConfig.objects.create(
        name=name,
        project=project,
        eval_template=template,
        config={"threshold": 0.5},
        mapping={"input": "input", "output": "output"},
        filters={},
    )


def _make_trace_eval_output_str(config, trace_id, output_str):
    return EvalLogger.objects.create(
        trace_id=trace_id,
        observation_span_id=f"span-{uuid.uuid4().hex[:12]}",
        custom_eval_config=config,
        target_type=EvalTargetType.SPAN,
        output_str=output_str,
        output_bool=False,
        eval_task_id=f"et-{uuid.uuid4().hex[:12]}",
    )


def _make_session_eval_output_str(config, session_id, output_str):
    return EvalLogger.objects.create(
        trace_session_id=session_id,
        custom_eval_config=config,
        target_type=EvalTargetType.SESSION,
        output_str=output_str,
        output_bool=False,
        eval_task_id=f"et-{uuid.uuid4().hex[:12]}",
    )


def _make_trace_judge_eval(config, trace_id, reason, score=0.25):
    return EvalLogger.objects.create(
        trace_id=trace_id,
        observation_span_id=f"span-{uuid.uuid4().hex[:12]}",
        custom_eval_config=config,
        target_type=EvalTargetType.SPAN,
        output_float=score,
        eval_explanation=reason,
        eval_task_id=f"et-{uuid.uuid4().hex[:12]}",
    )


def _make_deep_analysis(project, trace_id):
    analysis = TraceErrorAnalysis.objects.create(trace_id=trace_id, project=project)
    TraceErrorDetail.objects.create(
        analysis=analysis,
        error_id="E001",
        category="Tool & System Failures > Audio Playback > Missing Audio",
        impact="HIGH",
        urgency_to_fix="IMMEDIATE",
        description=f"Playback broke on {RECORDING_URL} during handoff.",
        root_causes=[
            f"Agent dropped audio at {RECORDING_URL}, after greeting.",
        ],
        recommendation=f"Inspect clip {STEREO_URL} before retrying transfer.",
        immediate_fix=f"Disable fallback stream {EXTRA_URL} on timeout.",
        llm_analysis=f"Detailed trace review saw {RECORDING_URL} in tool output.",
        evidence_snippets=[
            f"Snippet referencing {STEREO_URL} in response",
            "Non-URL diagnostic snippet",
        ],
    )
    return analysis


def _make_linear_connection(organization, workspace):
    return IntegrationConnection.objects.create(
        organization=organization,
        workspace=workspace,
        platform=IntegrationPlatform.LINEAR,
        display_name="Linear Workspace",
        host_url="https://api.linear.app",
        encrypted_credentials=b"encrypted-linear-token",
        external_project_name=f"linear-{uuid.uuid4().hex[:8]}",
        status=ConnectionStatus.ACTIVE,
    )


def _share_issue(auth_client, cluster_id):
    response = auth_client.post(
        "/tracer/shared-links/",
        data={
            "resource_type": "error_feed_issue",
            "resource_id": cluster_id,
            "access_type": "public",
        },
        format="json",
    )
    assert response.status_code == status.HTTP_201_CREATED, response.json()
    return response.json()["result"]["token"]


def _assert_no_urls_in_payload(payload):
    serialized = json.dumps(payload, default=str)
    assert "://" not in serialized
    for url in ALL_TEXT_URLS:
        assert url not in serialized


def _assert_503_unavailable(response):
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "service_unavailable"
    body = response.content.decode()
    for url in ALL_TEXT_URLS:
        assert url not in body


# ---------------------------------------------------------------------------
# Surface 1 & 2: Root-cause text and deep-analysis text
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_root_cause_and_deep_analysis_strip_urls_for_withheld_trace(
    auth_client,
    organization,
    workspace,
    error_feed_licensed,
    monkeypatch,
    level,
):
    project = _make_project(organization, workspace)
    cluster = _make_cluster(project)
    trace_id = str(uuid.uuid4())
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
    _make_deep_analysis(project, trace_id)
    call = linked_call(organization, workspace, level)

    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({trace_id: [(linked_attributes(call.id), None)]}),
    )

    response = auth_client.get(
        f"/tracer/feed/issues/{cluster.cluster_id}/root-cause/",
        {"trace_id": trace_id},
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    result = response.json()["result"]
    assert result["status"] == "done"
    _assert_no_urls_in_payload(result["root_causes"])
    _assert_no_urls_in_payload(result["recommendations"])
    _assert_no_urls_in_payload(result["immediate_fix"])
    assert "Agent dropped audio" in result["root_causes"][0]["description"]
    assert "Agent dropped audio" in result["root_causes"][0]["title"]
    rec = result["recommendations"][0]
    assert rec["root_cause_link"] == 1
    assert "Inspect clip" in rec["description"]
    assert "Disable fallback stream" in rec["immediate_fix"]
    assert "Detailed trace review" in rec["insights"]
    assert "Non-URL diagnostic snippet" in rec["evidence"]
    assert "Disable fallback stream" in result["immediate_fix"]


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_root_cause_and_deep_analysis_keep_urls_for_kept_trace(
    auth_client,
    organization,
    workspace,
    error_feed_licensed,
    monkeypatch,
    level,
):
    project = _make_project(organization, workspace)
    cluster = _make_cluster(project)
    trace_id = str(uuid.uuid4())
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
    _make_deep_analysis(project, trace_id)
    call = linked_call(organization, workspace, level)

    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({trace_id: [(linked_attributes(call.id), None)]}),
    )

    response = auth_client.get(
        f"/tracer/feed/issues/{cluster.cluster_id}/root-cause/",
        {"trace_id": trace_id},
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    result = response.json()["result"]
    assert RECORDING_URL in result["root_causes"][0]["description"]
    rec = result["recommendations"][0]
    assert STEREO_URL in rec["description"]
    assert EXTRA_URL in rec["immediate_fix"]
    assert RECORDING_URL in rec["insights"]
    assert any(STEREO_URL in s for s in rec["evidence"])
    assert EXTRA_URL in result["immediate_fix"]


def test_root_cause_and_deep_analysis_serve_strict_when_trace_missing_from_store(
    auth_client, organization, workspace, error_feed_licensed, monkeypatch
):
    project = _make_project(organization, workspace)
    cluster = _make_cluster(project)
    trace_id = str(uuid.uuid4())
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
    _make_deep_analysis(project, trace_id)

    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({}),
    )

    response = auth_client.get(
        f"/tracer/feed/issues/{cluster.cluster_id}/root-cause/",
        {"trace_id": trace_id},
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    result = response.json()["result"]
    _assert_no_urls_in_payload(result["root_causes"])
    _assert_no_urls_in_payload(result["recommendations"])
    _assert_no_urls_in_payload(result["immediate_fix"])


def test_root_cause_and_deep_analysis_serve_strict_without_organization(
    organization, workspace, monkeypatch
):
    project = _make_project(organization, workspace)
    cluster = _make_cluster(project)
    trace_id = str(uuid.uuid4())
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
    _make_deep_analysis(project, trace_id)
    sent: list = []
    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({}, sent=sent),
    )

    result = feed_service.get_deep_analysis(
        cluster.cluster_id,
        [str(project.id)],
        trace_id=trace_id,
        organization=None,
    )

    assert result is not None
    assert sent == []
    _assert_no_urls_in_payload(
        [
            [rc.title for rc in result.root_causes],
            [rc.description for rc in result.root_causes],
            [
                (
                    rec.title,
                    rec.description,
                    rec.immediate_fix,
                    rec.insights,
                    rec.evidence,
                )
                for rec in result.recommendations
            ],
            result.immediate_fix,
        ]
    )


def test_root_cause_and_deep_analysis_return_503_when_evidence_read_fails(
    auth_client, organization, workspace, error_feed_licensed, monkeypatch
):
    project = _make_project(organization, workspace)
    cluster = _make_cluster(project)
    trace_id = str(uuid.uuid4())
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
    _make_deep_analysis(project, trace_id)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("clickhouse evidence unavailable")

    monkeypatch.setattr(simulation_recordings, "evidence_execute", _boom)

    response = auth_client.get(
        f"/tracer/feed/issues/{cluster.cluster_id}/root-cause/",
        {"trace_id": trace_id},
    )

    _assert_503_unavailable(response)


def test_root_cause_and_deep_analysis_return_503_when_recording_lookup_fails(
    auth_client, organization, workspace, error_feed_licensed, monkeypatch
):
    project = _make_project(organization, workspace)
    cluster = _make_cluster(project)
    trace_id = str(uuid.uuid4())
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
    _make_deep_analysis(project, trace_id)

    def _pg_down(*_args, **_kwargs):
        raise RecordingLookupUnavailable("postgres recording lookup failed")

    monkeypatch.setattr(simulation_recordings, "trace_row_metadata", _pg_down)

    response = auth_client.get(
        f"/tracer/feed/issues/{cluster.cluster_id}/root-cause/",
        {"trace_id": trace_id},
    )

    _assert_503_unavailable(response)


def test_root_cause_withholds_trace_linked_in_trace_row_metadata_only(
    auth_client, organization, workspace, error_feed_licensed, monkeypatch
):
    project = _make_project(organization, workspace)
    cluster = _make_cluster(project)
    trace_id = str(uuid.uuid4())
    call = linked_call(organization, workspace, "traces")
    Trace.objects.create(
        id=trace_id,
        project=project,
        name="Voice call trace",
        metadata={SIMULATION_MARK_KEY: str(call.id)},
    )
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
    _make_deep_analysis(project, trace_id)

    # Stored span carries no call link; only Postgres trace metadata does.
    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({trace_id: [({"call.status": "ended"}, None)]}),
    )

    response = auth_client.get(
        f"/tracer/feed/issues/{cluster.cluster_id}/root-cause/",
        {"trace_id": trace_id},
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    result = response.json()["result"]
    _assert_no_urls_in_payload(result["root_causes"])
    _assert_no_urls_in_payload(result["recommendations"])
    _assert_no_urls_in_payload(result["immediate_fix"])


def test_root_cause_withholds_trace_marked_in_stored_resource_version(
    auth_client, organization, workspace, error_feed_licensed, monkeypatch
):
    project = _make_project(organization, workspace)
    cluster = _make_cluster(project)
    trace_id = str(uuid.uuid4())
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
    _make_deep_analysis(project, trace_id)

    # One stored span version carries only a simulation resource mark.
    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for(
            {
                trace_id: [
                    ({"call.status": "ended"}, None, None),
                    ({}, None, {RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE}),
                ]
            }
        ),
    )

    response = auth_client.get(
        f"/tracer/feed/issues/{cluster.cluster_id}/root-cause/",
        {"trace_id": trace_id},
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    result = response.json()["result"]
    _assert_no_urls_in_payload(result["root_causes"])
    _assert_no_urls_in_payload(result["recommendations"])
    _assert_no_urls_in_payload(result["immediate_fix"])


# ---------------------------------------------------------------------------
# Surface 3: Sidebar eval output_str (signed-in and public shared issue link)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_sidebar_eval_output_str_strips_urls_for_withheld_trace(
    auth_client,
    organization,
    workspace,
    no_clickhouse,
    error_feed_licensed,
    monkeypatch,
    level,
):
    project = _make_project(organization, workspace)
    cluster = _make_cluster(project)
    trace_id = str(uuid.uuid4())
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
    config = _make_eval_config(project, organization, workspace, "Audio Policy")
    _make_trace_eval_output_str(config, trace_id, f"Policy mismatch on {RECORDING_URL}")
    call = linked_call(organization, workspace, level)

    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({trace_id: [(linked_attributes(call.id), None)]}),
    )

    for query in ({"trace_id": trace_id}, {}):
        response = auth_client.get(
            f"/tracer/feed/issues/{cluster.cluster_id}/sidebar/", query
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        evals = response.json()["result"]["evaluations"]
        assert len(evals) == 1
        assert evals[0]["label"] == "Audio Policy"
        assert "Policy mismatch" in evals[0]["value"]
        _assert_no_urls_in_payload(evals[0]["value"])


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_sidebar_eval_output_str_keeps_urls_for_kept_trace(
    auth_client,
    organization,
    workspace,
    no_clickhouse,
    error_feed_licensed,
    monkeypatch,
    level,
):
    project = _make_project(organization, workspace)
    cluster = _make_cluster(project)
    trace_id = str(uuid.uuid4())
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
    config = _make_eval_config(project, organization, workspace, "Audio Policy")
    expected = f"Policy mismatch on {RECORDING_URL}"
    _make_trace_eval_output_str(config, trace_id, expected)
    call = linked_call(organization, workspace, level)

    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({trace_id: [(linked_attributes(call.id), None)]}),
    )

    for query in ({"trace_id": trace_id}, {}):
        response = auth_client.get(
            f"/tracer/feed/issues/{cluster.cluster_id}/sidebar/", query
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        evals = response.json()["result"]["evaluations"]
        assert evals[0]["value"] == expected


def test_sidebar_eval_output_str_strips_label_when_any_backing_trace_is_withheld(
    auth_client,
    organization,
    workspace,
    no_clickhouse,
    error_feed_licensed,
    monkeypatch,
):
    project = _make_project(organization, workspace)
    cluster = _make_cluster(project)
    kept_tid = str(uuid.uuid4())
    withheld_tid = str(uuid.uuid4())
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=kept_tid)
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=withheld_tid)
    config = _make_eval_config(project, organization, workspace, "Mixed Verdict")
    _make_trace_eval_output_str(config, kept_tid, f"Shared clip {RECORDING_URL}")
    _make_trace_eval_output_str(config, withheld_tid, f"Shared clip {RECORDING_URL}")
    kept_call = linked_call(organization, workspace, "full")
    withheld_call = linked_call(organization, workspace, "traces")

    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for(
            {
                kept_tid: [(linked_attributes(kept_call.id), None)],
                withheld_tid: [(linked_attributes(withheld_call.id), None)],
            }
        ),
    )

    cluster_wide = auth_client.get(f"/tracer/feed/issues/{cluster.cluster_id}/sidebar/")
    assert cluster_wide.status_code == status.HTTP_200_OK
    _assert_no_urls_in_payload(cluster_wide.json()["result"]["evaluations"][0]["value"])

    kept_only = auth_client.get(
        f"/tracer/feed/issues/{cluster.cluster_id}/sidebar/",
        {"trace_id": kept_tid},
    )
    assert kept_only.status_code == status.HTTP_200_OK
    assert RECORDING_URL in kept_only.json()["result"]["evaluations"][0]["value"]

    withheld_only = auth_client.get(
        f"/tracer/feed/issues/{cluster.cluster_id}/sidebar/",
        {"trace_id": withheld_tid},
    )
    assert withheld_only.status_code == status.HTTP_200_OK
    _assert_no_urls_in_payload(
        withheld_only.json()["result"]["evaluations"][0]["value"]
    )


def test_sidebar_session_eval_output_str_strips_urls_when_session_trace_withheld(
    auth_client,
    organization,
    workspace,
    no_clickhouse,
    error_feed_licensed,
    monkeypatch,
):
    project = _make_project(organization, workspace)
    cluster = _make_cluster(project)
    session_id = str(uuid.uuid4())
    kept_tid = str(uuid.uuid4())
    withheld_tid = str(uuid.uuid4())
    ErrorClusterTraces.objects.create(cluster=cluster, trace_session_id=session_id)
    config = _make_eval_config(project, organization, workspace, "Session Verdict")
    _make_session_eval_output_str(config, session_id, f"Session failed at {STEREO_URL}")
    kept_call = linked_call(organization, workspace, "full")
    withheld_call = linked_call(organization, workspace, "traces")

    monkeypatch.setattr(
        feed,
        "_session_traces_map",
        lambda _sids, _pid: {session_id: [kept_tid, withheld_tid]},
    )
    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for(
            {
                kept_tid: [(linked_attributes(kept_call.id), None)],
                withheld_tid: [(linked_attributes(withheld_call.id), None)],
            }
        ),
    )

    response = auth_client.get(f"/tracer/feed/issues/{cluster.cluster_id}/sidebar/")

    assert response.status_code == status.HTTP_200_OK, response.json()
    evals = response.json()["result"]["evaluations"]
    assert len(evals) == 1
    assert "Session failed" in evals[0]["value"]
    _assert_no_urls_in_payload(evals[0]["value"])


def test_sidebar_eval_output_str_serves_strict_when_trace_missing_from_store(
    auth_client,
    organization,
    workspace,
    no_clickhouse,
    error_feed_licensed,
    monkeypatch,
):
    project = _make_project(organization, workspace)
    cluster = _make_cluster(project)
    trace_id = str(uuid.uuid4())
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
    config = _make_eval_config(project, organization, workspace, "Audio Policy")
    _make_trace_eval_output_str(config, trace_id, f"Policy mismatch on {RECORDING_URL}")

    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({}),
    )

    response = auth_client.get(
        f"/tracer/feed/issues/{cluster.cluster_id}/sidebar/",
        {"trace_id": trace_id},
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    evals = response.json()["result"]["evaluations"]
    assert "Policy mismatch" in evals[0]["value"]
    _assert_no_urls_in_payload(evals[0]["value"])


def test_sidebar_eval_output_str_serves_strict_without_organization(
    organization, workspace, no_clickhouse, monkeypatch
):
    project = _make_project(organization, workspace)
    cluster = _make_cluster(project)
    trace_id = str(uuid.uuid4())
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
    config = _make_eval_config(project, organization, workspace, "Audio Policy")
    _make_trace_eval_output_str(config, trace_id, f"Policy mismatch on {RECORDING_URL}")
    sent: list = []
    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({}, sent=sent),
    )

    sidebar = feed_service.get_sidebar(
        cluster.cluster_id,
        [str(project.id)],
        trace_id=trace_id,
        organization=None,
    )

    assert sidebar is not None
    assert sent == []
    assert "Policy mismatch" in (sidebar.evaluations[0].value or "")
    _assert_no_urls_in_payload(sidebar.evaluations[0].value)


def test_sidebar_returns_503_when_evidence_read_fails(
    auth_client,
    organization,
    workspace,
    no_clickhouse,
    error_feed_licensed,
    monkeypatch,
):
    project = _make_project(organization, workspace)
    cluster = _make_cluster(project)
    trace_id = str(uuid.uuid4())
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
    config = _make_eval_config(project, organization, workspace, "Audio Policy")
    _make_trace_eval_output_str(config, trace_id, f"Policy mismatch on {RECORDING_URL}")

    def _boom(*_args, **_kwargs):
        raise RuntimeError("clickhouse evidence unavailable")

    monkeypatch.setattr(simulation_recordings, "evidence_execute", _boom)

    response = auth_client.get(
        f"/tracer/feed/issues/{cluster.cluster_id}/sidebar/",
        {"trace_id": trace_id},
    )

    _assert_503_unavailable(response)


def test_sidebar_returns_503_when_recording_lookup_fails(
    auth_client,
    organization,
    workspace,
    no_clickhouse,
    error_feed_licensed,
    monkeypatch,
):
    project = _make_project(organization, workspace)
    cluster = _make_cluster(project)
    trace_id = str(uuid.uuid4())
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
    config = _make_eval_config(project, organization, workspace, "Audio Policy")
    _make_trace_eval_output_str(config, trace_id, f"Policy mismatch on {RECORDING_URL}")

    def _pg_down(*_args, **_kwargs):
        raise RecordingLookupUnavailable("postgres lookup failed")

    monkeypatch.setattr(simulation_recordings, "trace_row_metadata", _pg_down)

    response = auth_client.get(
        f"/tracer/feed/issues/{cluster.cluster_id}/sidebar/",
        {"trace_id": trace_id},
    )

    _assert_503_unavailable(response)


def test_shared_issue_sidebar_and_resolve_follow_recording_rules(
    api_client,
    auth_client,
    organization,
    workspace,
    no_clickhouse,
    error_feed_licensed,
    monkeypatch,
):
    project = _make_project(organization, workspace)
    cluster = _make_cluster(project)
    trace_id = str(uuid.uuid4())
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
    config = _make_eval_config(project, organization, workspace, "Shared Policy")
    raw_value = f"Verdict linked to {RECORDING_URL}"
    _make_trace_eval_output_str(config, trace_id, raw_value)
    token = _share_issue(auth_client, cluster.cluster_id)

    withheld_call = linked_call(organization, workspace, "traces")
    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({trace_id: [(linked_attributes(withheld_call.id), None)]}),
    )

    sidebar_res = api_client.get(
        f"/tracer/shared/{token}/sidebar/", {"trace_id": trace_id}
    )
    resolved_res = api_client.get(f"/tracer/shared/{token}/")

    assert sidebar_res.status_code == status.HTTP_200_OK, sidebar_res.json()
    _assert_no_urls_in_payload(sidebar_res.json()["result"]["evaluations"][0]["value"])
    assert resolved_res.status_code == status.HTTP_200_OK, resolved_res.json()
    _assert_no_urls_in_payload(
        resolved_res.json()["data"]["sidebar"]["evaluations"][0]["value"]
    )

    kept_call = linked_call(organization, workspace, "full")
    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({trace_id: [(linked_attributes(kept_call.id), None)]}),
    )

    sidebar_kept = api_client.get(
        f"/tracer/shared/{token}/sidebar/", {"trace_id": trace_id}
    )
    resolved_kept = api_client.get(f"/tracer/shared/{token}/")

    assert sidebar_kept.status_code == status.HTTP_200_OK
    assert sidebar_kept.json()["result"]["evaluations"][0]["value"] == raw_value
    assert resolved_kept.status_code == status.HTTP_200_OK
    assert (
        resolved_kept.json()["data"]["sidebar"]["evaluations"][0]["value"] == raw_value
    )


def test_shared_issue_sidebar_and_resolve_fail_closed_when_evidence_fails(
    api_client,
    auth_client,
    organization,
    workspace,
    no_clickhouse,
    error_feed_licensed,
    monkeypatch,
):
    project = _make_project(organization, workspace)
    cluster = _make_cluster(project)
    trace_id = str(uuid.uuid4())
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
    config = _make_eval_config(project, organization, workspace, "Shared Policy")
    _make_trace_eval_output_str(config, trace_id, f"Verdict linked to {RECORDING_URL}")
    token = _share_issue(auth_client, cluster.cluster_id)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("clickhouse evidence unavailable")

    monkeypatch.setattr(simulation_recordings, "evidence_execute", _boom)

    sidebar_res = api_client.get(
        f"/tracer/shared/{token}/sidebar/", {"trace_id": trace_id}
    )
    resolved_res = api_client.get(f"/tracer/shared/{token}/")

    assert sidebar_res.status_code == status.HTTP_404_NOT_FOUND
    assert RECORDING_URL not in sidebar_res.content.decode()
    assert resolved_res.status_code == status.HTTP_200_OK
    assert resolved_res.json()["data"]["sidebar"] is None
    assert RECORDING_URL not in json.dumps(resolved_res.json()["data"]["sidebar"])


# ---------------------------------------------------------------------------
# Surface 4: Linear write paths (create-linear-issue and RCA comment)
# ---------------------------------------------------------------------------


@override_settings(APP_BASE_URL=APP_BASE_URL)
@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_create_linear_issue_strips_urls_from_judge_reason_and_rca_for_withheld_trace(
    auth_client,
    organization,
    workspace,
    error_feed_licensed,
    monkeypatch,
    level,
):
    project = _make_project(organization, workspace)
    trace_id = str(uuid.uuid4())
    cluster = _make_cluster(
        project,
        rca_synthesis=f"Calls dropped after fetching {STEREO_URL} from storage.",
        rca_fix=f"Guard handler before reading {EXTRA_URL}.",
        rca_confidence="H",
        rca_evidence_trace_ids=[trace_id],
    )
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
    config = _make_eval_config(project, organization, workspace, "Judge Eval")
    _make_trace_judge_eval(
        config,
        trace_id,
        f"Assistant referenced audio clip {RECORDING_URL} incorrectly.",
    )
    _make_linear_connection(organization, workspace)
    call = linked_call(organization, workspace, level)

    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({trace_id: [(linked_attributes(call.id), None)]}),
    )
    issue_reply = {
        "url": "https://linear.app/example/issue/ENG-101",
        "identifier": "ENG-101",
        "title": "Voice tool call failed",
    }
    with (
        patch(
            "tracer.views.feed.linear_issue_view.CredentialManager.decrypt",
            return_value={"token": "linear-secret"},
        ),
        patch(
            "integrations.services.linear_service.LinearService.create_issue",
            return_value=issue_reply,
        ) as create_issue,
    ):
        response = auth_client.post(
            f"/tracer/feed/issues/{cluster.cluster_id}/create-linear-issue/",
            {"team_id": "team-voice", "trace_id": trace_id},
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK, response.json()
    create_issue.assert_called_once()
    description = create_issue.call_args.kwargs["description"]
    assert f"{APP_BASE_URL}/dashboard/error-feed/{cluster.cluster_id}" in description
    assert "Calls dropped after fetching" in description
    assert "Guard handler before reading" in description
    assert "Assistant referenced audio clip" in description
    for url in ALL_TEXT_URLS:
        assert url not in description


@override_settings(APP_BASE_URL=APP_BASE_URL)
@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_create_linear_issue_keeps_judge_url_for_kept_trace_and_strips_rca_urls(
    auth_client,
    organization,
    workspace,
    error_feed_licensed,
    monkeypatch,
    level,
):
    project = _make_project(organization, workspace)
    trace_id = str(uuid.uuid4())
    cluster = _make_cluster(
        project,
        rca_synthesis=f"Calls dropped after fetching {STEREO_URL} from storage.",
        rca_fix=f"Guard handler before reading {EXTRA_URL}.",
        rca_confidence="H",
        rca_evidence_trace_ids=[trace_id],
    )
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
    config = _make_eval_config(project, organization, workspace, "Judge Eval")
    _make_trace_judge_eval(
        config,
        trace_id,
        f"Assistant referenced audio clip {RECORDING_URL} incorrectly.",
    )
    _make_linear_connection(organization, workspace)
    call = linked_call(organization, workspace, level)

    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({trace_id: [(linked_attributes(call.id), None)]}),
    )
    issue_reply = {
        "url": "https://linear.app/example/issue/ENG-102",
        "identifier": "ENG-102",
        "title": "Voice tool call failed",
    }
    with (
        patch(
            "tracer.views.feed.linear_issue_view.CredentialManager.decrypt",
            return_value={"token": "linear-secret"},
        ),
        patch(
            "integrations.services.linear_service.LinearService.create_issue",
            return_value=issue_reply,
        ) as create_issue,
    ):
        response = auth_client.post(
            f"/tracer/feed/issues/{cluster.cluster_id}/create-linear-issue/",
            {"team_id": "team-voice", "trace_id": trace_id},
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK, response.json()
    description = create_issue.call_args.kwargs["description"]
    # Sampled-trace judge reasoning preserves its URL for kept traces, while
    # cluster RCA synthesis/fix always follow the URL-free RCA payload rule.
    assert RECORDING_URL in description
    assert "Calls dropped after fetching" in description
    assert "Guard handler before reading" in description
    assert STEREO_URL not in description
    assert EXTRA_URL not in description


@override_settings(APP_BASE_URL=APP_BASE_URL)
def test_create_linear_issue_serves_strict_when_trace_missing_from_store(
    auth_client, organization, workspace, error_feed_licensed, monkeypatch
):
    project = _make_project(organization, workspace)
    trace_id = str(uuid.uuid4())
    cluster = _make_cluster(
        project,
        rca_synthesis=f"Synthesis referencing {STEREO_URL}.",
        rca_fix=f"Fix referencing {EXTRA_URL}.",
        rca_evidence_trace_ids=[trace_id],
    )
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
    config = _make_eval_config(project, organization, workspace, "Judge Eval")
    _make_trace_judge_eval(config, trace_id, f"Judge saw {RECORDING_URL}.")
    _make_linear_connection(organization, workspace)

    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({}),
    )
    issue_reply = {
        "url": "https://linear.app/example/issue/ENG-103",
        "identifier": "ENG-103",
        "title": "Voice tool call failed",
    }
    with (
        patch(
            "tracer.views.feed.linear_issue_view.CredentialManager.decrypt",
            return_value={"token": "linear-secret"},
        ),
        patch(
            "integrations.services.linear_service.LinearService.create_issue",
            return_value=issue_reply,
        ) as create_issue,
    ):
        response = auth_client.post(
            f"/tracer/feed/issues/{cluster.cluster_id}/create-linear-issue/",
            {"team_id": "team-voice", "trace_id": trace_id},
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK, response.json()
    description = create_issue.call_args.kwargs["description"]
    assert f"{APP_BASE_URL}/dashboard/error-feed/{cluster.cluster_id}" in description
    for url in ALL_TEXT_URLS:
        assert url not in description


@override_settings(APP_BASE_URL=APP_BASE_URL)
def test_build_issue_description_serves_strict_without_organization(
    organization, workspace, monkeypatch
):
    project = _make_project(organization, workspace)
    trace_id = str(uuid.uuid4())
    cluster = _make_cluster(
        project,
        rca_synthesis=f"Synthesis referencing {STEREO_URL}.",
        rca_fix=f"Fix referencing {EXTRA_URL}.",
        rca_evidence_trace_ids=[trace_id],
    )
    config = _make_eval_config(project, organization, workspace, "Judge Eval")
    _make_trace_judge_eval(config, trace_id, f"Judge saw {RECORDING_URL}.")
    sent: list = []
    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({}, sent=sent),
    )

    description = _build_issue_description(cluster, trace_id, organization=None)

    assert sent == []
    assert f"{APP_BASE_URL}/dashboard/error-feed/{cluster.cluster_id}" in description
    assert "Synthesis referencing" in description
    assert "Judge saw" in description
    for url in ALL_TEXT_URLS:
        assert url not in description


def test_create_linear_issue_returns_503_and_does_not_write_when_evidence_fails(
    auth_client, organization, workspace, error_feed_licensed, monkeypatch
):
    project = _make_project(organization, workspace)
    trace_id = str(uuid.uuid4())
    cluster = _make_cluster(project)
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
    config = _make_eval_config(project, organization, workspace, "Judge Eval")
    _make_trace_judge_eval(config, trace_id, f"Judge saw {RECORDING_URL}.")
    _make_linear_connection(organization, workspace)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("clickhouse evidence unavailable")

    monkeypatch.setattr(simulation_recordings, "evidence_execute", _boom)
    with (
        patch(
            "tracer.views.feed.linear_issue_view.CredentialManager.decrypt",
            return_value={"token": "linear-secret"},
        ),
        patch(
            "integrations.services.linear_service.LinearService.create_issue"
        ) as create_issue,
    ):
        response = auth_client.post(
            f"/tracer/feed/issues/{cluster.cluster_id}/create-linear-issue/",
            {"team_id": "team-voice", "trace_id": trace_id},
            format="json",
        )

    _assert_503_unavailable(response)
    create_issue.assert_not_called()


def test_create_linear_issue_returns_503_and_does_not_write_when_lookup_fails(
    auth_client, organization, workspace, error_feed_licensed, monkeypatch
):
    project = _make_project(organization, workspace)
    trace_id = str(uuid.uuid4())
    cluster = _make_cluster(project)
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
    config = _make_eval_config(project, organization, workspace, "Judge Eval")
    _make_trace_judge_eval(config, trace_id, f"Judge saw {RECORDING_URL}.")
    _make_linear_connection(organization, workspace)

    def _pg_down(*_args, **_kwargs):
        raise RecordingLookupUnavailable("postgres lookup failed")

    monkeypatch.setattr(simulation_recordings, "trace_row_metadata", _pg_down)
    with (
        patch(
            "tracer.views.feed.linear_issue_view.CredentialManager.decrypt",
            return_value={"token": "linear-secret"},
        ),
        patch(
            "integrations.services.linear_service.LinearService.create_issue"
        ) as create_issue,
    ):
        response = auth_client.post(
            f"/tracer/feed/issues/{cluster.cluster_id}/create-linear-issue/",
            {"team_id": "team-voice", "trace_id": trace_id},
            format="json",
        )

    _assert_503_unavailable(response)
    create_issue.assert_not_called()


@override_settings(APP_BASE_URL=APP_BASE_URL)
def test_post_rca_comment_always_strips_rca_urls_without_trace_lookup(
    organization, workspace, monkeypatch
):
    project = _make_project(organization, workspace)
    trace_id = str(uuid.uuid4())
    cluster = _make_cluster(
        project,
        rca_synthesis=f"RCA traced audio failure to {RECORDING_URL}.",
        rca_fix=f"Skip playback of {STEREO_URL} when empty.",
        rca_confidence="H",
        rca_evidence_trace_ids=[trace_id],
        external_issue_id="ENG-202",
        external_issue_url="https://linear.app/example/issue/ENG-202",
    )
    _make_linear_connection(organization, workspace)
    sent: list = []
    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({}, sent=sent),
    )

    for level in ("traces", "full"):
        linked_call(organization, workspace, level)
        with (
            patch(
                "integrations.services.credentials.CredentialManager.decrypt",
                return_value={"token": "linear-secret"},
            ),
            patch(
                "integrations.services.linear_service.LinearService.create_comment"
            ) as create_comment,
        ):
            posted = feed_service.post_rca_comment_to_linked_issue(str(cluster.id))
            assert posted is True
            create_comment.assert_called_once()
            comment = create_comment.call_args.args[2]
            assert (
                f"{APP_BASE_URL}/dashboard/error-feed/{cluster.cluster_id}" in comment
            )
            assert "RCA traced audio failure" in comment
            assert "Skip playback of" in comment
            assert RECORDING_URL not in comment
            assert STEREO_URL not in comment
    assert sent == []

    # When URL stripping leaves both synthesis and fix empty, no comment posts.
    cluster.rca_synthesis = RECORDING_URL
    cluster.rca_fix = None
    cluster.save(update_fields=["rca_synthesis", "rca_fix", "updated_at"])
    with (
        patch(
            "integrations.services.credentials.CredentialManager.decrypt",
            return_value={"token": "linear-secret"},
        ),
        patch(
            "integrations.services.linear_service.LinearService.create_comment"
        ) as create_comment,
    ):
        posted = feed_service.post_rca_comment_to_linked_issue(str(cluster.id))
        assert posted is False
        create_comment.assert_not_called()


# ---------------------------------------------------------------------------
# Surface 5: Agent-fix issue plan & selector RCA text (always URL-free)
# ---------------------------------------------------------------------------


def _plan_roots(trace_ids: list[str]):
    reader = MagicMock()
    reader.__enter__ = MagicMock(return_value=reader)
    reader.__exit__ = MagicMock(return_value=False)
    now = timezone.now()
    reader.trace_units.side_effect = lambda ids, project_id: {
        one: TraceUnit(observation_type="chain", session_id=None, start_time=now)
        for one in ids
        if one in trace_ids
    }
    return patch("tracer.services.trajectdb.span_reader.get_reader", return_value=reader)


def test_agent_fix_issue_plan_and_selector_always_strip_rca_urls(
    auth_client, organization, workspace, monkeypatch
):
    project = _make_project(organization, workspace)
    trace_id = str(uuid.uuid4())
    cluster = _make_cluster(
        project,
        rca_synthesis=f"Root cause observed on clip {RECORDING_URL}.",
        rca_fix=f"Guard retry loop before reading {STEREO_URL}.",
        rca_confidence="H",
        rca_evidence_trace_ids=[trace_id],
    )
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
    sent: list = []
    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({}, sent=sent),
    )

    with (
        patch("simulate.views.agent_fix_issue.check_ee_feature", return_value=None),
        _plan_roots([trace_id]),
    ):
        response = auth_client.get(
            "/simulate/api/agent-fix-issues/plan/",
            {"cluster_id": cluster.cluster_id, "project_id": str(project.id)},
        )

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert "Guard retry loop before reading" in (body["rca_fix"] or "")
    _assert_no_urls_in_payload(body["rca_fix"])
    assert RECORDING_URL not in response.content.decode()
    assert sent == []

    rca = issue_rca(cluster)
    assert "Root cause observed on clip" in (rca["synthesis"] or "")
    assert "Guard retry loop before reading" in (rca["fix"] or "")
    _assert_no_urls_in_payload(rca)

    # URL-only rca_fix collapses cleanly to None on both plan and selector.
    cluster.rca_fix = EXTRA_URL
    cluster.save(update_fields=["rca_fix", "updated_at"])
    with (
        patch("simulate.views.agent_fix_issue.check_ee_feature", return_value=None),
        _plan_roots([trace_id]),
    ):
        url_only_res = auth_client.get(
            "/simulate/api/agent-fix-issues/plan/",
            {"cluster_id": cluster.cluster_id, "project_id": str(project.id)},
        )

    assert url_only_res.status_code == status.HTTP_200_OK, url_only_res.content
    assert url_only_res.json()["rca_fix"] is None
    assert issue_rca(cluster)["fix"] is None
