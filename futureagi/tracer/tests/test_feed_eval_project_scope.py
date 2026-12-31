"""Error Feed issue pages show only the issue's own project's eval results.

Trace ids are chosen by the client, so two organizations can send traces with
the same id. EvalLogger rows carry no project or workspace column; the feed
selected an issue's member traces in the issue's project but then read their
eval rows by trace id alone. The judge explanation and score, the score badges
and the sidebar's evaluations could then show another organization's eval on
the same trace id, on the signed-in issue page and on public issue share
links alike. Each read now keeps only rows whose eval config belongs to the
issue's project; rows with no eval config are left out.

ClickHouse-backed reads are stubbed; the eval rows under test live in
Postgres.
"""

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.evals_metric import EvalTemplate
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger, EvalTargetType
from tracer.models.project import Project
from tracer.models.trace_error_analysis import (
    ClusterSource,
    ErrorClusterTraces,
    TraceErrorGroup,
)
from tracer.queries import feed
from tracer.views.feed.linear_issue_view import _build_issue_description

pytestmark = pytest.mark.django_db

SHARED_TRACE = str(uuid.uuid4())
CLUSTER_ID = "E-EVAL-SCOPE-1"
LOCAL_REASON = "The reply skipped the refund window check."
OTHER_ORG_REASON = "Reasoning written for another organization's trace."
UNOWNED_REASON = "Reasoning on a row with no eval config."


class _NoClickHouse:
    """``get_reader()`` stand-in: every ClickHouse read finds nothing."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __getattr__(self, _name):
        return lambda *args, **kwargs: None


def _members_without_ch(trace_ids, *_args, **_kwargs):
    return {str(t): feed._CHTraceShim(str(t), None) for t in trace_ids}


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
        patch.object(feed, "_users_by_day", return_value={}),
        patch.object(feed, "_users_affected_in_window", return_value=0),
        patch.object(feed, "_project_scope_total", return_value=10),
        # The recording gate's probe of the issue's traces: no span of them
        # has a resource mark.
        patch(
            "tracer.services.simulation_recordings.evidence_execute",
            return_value=[],
        ),
    ):
        yield


@pytest.fixture
def error_feed_licensed():
    with patch("tfc.ee_gating.check_ee_feature", return_value=None) as gate:
        yield gate


def _project(organization, workspace, name):
    return Project.objects.create(
        name=f"{name} {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _eval_config(project, organization, workspace, name):
    template = EvalTemplate.objects.create(
        name=f"{name} template {uuid.uuid4().hex[:8]}",
        description="Scores the agent reply",
        organization=organization,
        workspace=workspace,
        config={"type": "pass_fail", "criteria": "Follows the refund policy"},
    )
    return CustomEvalConfig.objects.create(
        name=name,
        project=project,
        eval_template=template,
        config={"threshold": 0.5},
        mapping={"input": "input", "output": "output"},
        filters={},
    )


def _trace_eval(config, score, reason, trace_id=SHARED_TRACE):
    """A span-target eval row on ``trace_id``. The trace and span FKs carry
    no database constraint, so no Postgres trace row is needed."""
    return EvalLogger.objects.create(
        trace_id=trace_id,
        observation_span_id=f"span-{uuid.uuid4().hex[:12]}",
        custom_eval_config=config,
        target_type=EvalTargetType.SPAN,
        output_float=score,
        eval_explanation=reason,
        eval_task_id=f"et-{uuid.uuid4().hex[:12]}",
    )


def _session_eval(config, session_id, score, reason):
    return EvalLogger.objects.create(
        trace_session_id=session_id,
        custom_eval_config=config,
        target_type=EvalTargetType.SESSION,
        output_float=score,
        eval_explanation=reason,
        eval_task_id=f"et-{uuid.uuid4().hex[:12]}",
    )


@pytest.fixture
def scope(organization, workspace, user):
    """A scanner issue in this organization whose member trace id is also
    used by another organization, which ran its own eval on that id."""
    local_project = _project(organization, workspace, "Local Feed Project")
    other_org = Organization.objects.create(name=f"Other Org {uuid.uuid4().hex[:8]}")
    other_workspace = Workspace.no_workspace_objects.create(
        name="Other Org Workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    other_project = _project(other_org, other_workspace, "Other Org Project")
    now = timezone.now()
    cluster = TraceErrorGroup.objects.create(
        project=local_project,
        cluster_id=CLUSTER_ID,
        target_type="error_feed",
        source=ClusterSource.SCANNER,
        error_type="tool_failure",
        issue_group="Tool Failures",
        title="Refund tool call failed",
        first_seen=now - timedelta(days=1),
        last_seen=now,
    )
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=SHARED_TRACE)
    return {
        "cluster": cluster,
        "local_config": _eval_config(
            local_project, organization, workspace, "Local Eval"
        ),
        "other_config": _eval_config(
            other_project, other_org, other_workspace, "Other Org Eval"
        ),
    }


@pytest.fixture
def both_evals(scope):
    """Local eval at 0.6; the other organization's eval scores lower (0.1),
    so an unscoped lowest-score pick shows the other organization's."""
    _trace_eval(scope["local_config"], 0.6, LOCAL_REASON)
    _trace_eval(scope["other_config"], 0.1, OTHER_ORG_REASON)
    return scope


@pytest.fixture
def only_other_org_eval(scope):
    _trace_eval(scope["other_config"], 0.1, OTHER_ORG_REASON)
    return scope


def _share_issue(auth_client):
    response = auth_client.post(
        "/tracer/shared-links/",
        data={
            "resource_type": "error_feed_issue",
            "resource_id": CLUSTER_ID,
            "access_type": "public",
        },
        format="json",
    )
    assert response.status_code == status.HTTP_201_CREATED, response.json()
    return response.json()["result"]["token"]


def _only_card(overview):
    cards = overview["representative_traces"]
    assert [card["id"] for card in cards] == [SHARED_TRACE]
    return cards[0]


# ---------------------------------------------------------------------------
# Signed-in issue page
# ---------------------------------------------------------------------------


def test_issue_overview_shows_only_the_local_eval(
    auth_client, both_evals, no_clickhouse, error_feed_licensed
):
    response = auth_client.get(f"/tracer/feed/issues/{CLUSTER_ID}/overview/")

    assert response.status_code == status.HTTP_200_OK, response.json()
    card = _only_card(response.json()["result"])
    assert card["evidence"]["judge_reason"] == LOCAL_REASON
    assert card["evidence"]["score"] == pytest.approx(0.6)
    assert card["summary"]["eval_score"] == pytest.approx(0.6)


def test_issue_overview_shows_no_eval_from_another_organization(
    auth_client, only_other_org_eval, no_clickhouse, error_feed_licensed
):
    response = auth_client.get(f"/tracer/feed/issues/{CLUSTER_ID}/overview/")

    assert response.status_code == status.HTTP_200_OK, response.json()
    card = _only_card(response.json()["result"])
    assert card["evidence"]["judge_reason"] is None
    assert card["evidence"]["score"] is None
    assert card["summary"]["eval_score"] is None


def test_issue_sidebar_shows_only_the_local_eval(
    auth_client, both_evals, no_clickhouse, error_feed_licensed
):
    response = auth_client.get(
        f"/tracer/feed/issues/{CLUSTER_ID}/sidebar/", {"trace_id": SHARED_TRACE}
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    sidebar = response.json()["result"]
    assert [e["label"] for e in sidebar["evaluations"]] == ["Local Eval"]
    assert sidebar["evaluations"][0]["score"] == pytest.approx(0.6)
    assert sidebar["ai_metadata"]["eval_score"] == pytest.approx(0.6)


def test_issue_sidebar_shows_no_eval_from_another_organization(
    auth_client, only_other_org_eval, no_clickhouse, error_feed_licensed
):
    selected = auth_client.get(
        f"/tracer/feed/issues/{CLUSTER_ID}/sidebar/", {"trace_id": SHARED_TRACE}
    )
    cluster_wide = auth_client.get(f"/tracer/feed/issues/{CLUSTER_ID}/sidebar/")

    for response in (selected, cluster_wide):
        assert response.status_code == status.HTTP_200_OK, response.json()
        sidebar = response.json()["result"]
        assert sidebar["evaluations"] == []
        assert sidebar["ai_metadata"]["eval_score"] is None


def test_issue_sidebar_sends_a_verdict_per_eval_shape(
    auth_client, scope, organization, workspace, no_clickhouse, error_feed_licensed
):
    project = scope["cluster"].project
    outputs = {
        "Bool Eval": {"output_bool": False},
        "Judge Eval": {"output_float": 0.2},
        "Label Eval": {"output_str": "positive"},
    }
    for name, output in outputs.items():
        EvalLogger.objects.create(
            trace_id=SHARED_TRACE,
            observation_span_id=f"span-{uuid.uuid4().hex[:12]}",
            custom_eval_config=_eval_config(project, organization, workspace, name),
            target_type=EvalTargetType.SPAN,
            eval_task_id=f"et-{uuid.uuid4().hex[:12]}",
            **output,
        )

    response = auth_client.get(
        f"/tracer/feed/issues/{CLUSTER_ID}/sidebar/", {"trace_id": SHARED_TRACE}
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    rows = {e["label"]: e for e in response.json()["result"]["evaluations"]}
    assert (rows["Bool Eval"]["result"], rows["Bool Eval"]["value"]) == (
        "failed",
        "Failed",
    )
    assert rows["Judge Eval"]["result"] == "failed"
    assert rows["Judge Eval"]["score"] == pytest.approx(0.2)
    assert rows["Label Eval"]["result"] == "unscored"


def test_traces_and_trends_tabs_score_only_the_local_eval(both_evals, no_clickhouse):
    project_id = str(both_evals["cluster"].project_id)

    tab = feed.get_traces_tab(CLUSTER_ID, [project_id])
    metrics = feed._fetch_trend_metrics(CLUSTER_ID, project_id, days=14)
    trends = feed._fetch_score_trends(both_evals["cluster"], 14, project_id=project_id)

    assert tab.aggregates.avg_score == pytest.approx(0.6)
    assert [row.score for row in tab.traces] == [pytest.approx(0.6)]
    score = next(m for m in metrics if m.label == "Avg eval score")
    assert score.value == "0.60"
    assert [t.label for t in trends] == ["Local Eval"]


def test_eval_rows_without_an_eval_config_are_left_out(scope, no_clickhouse):
    _trace_eval(scope["local_config"], 0.6, LOCAL_REASON)
    # Lowest score, but no eval config: its owner cannot be checked.
    _trace_eval(None, 0.0, UNOWNED_REASON)

    overview = feed.get_overview(CLUSTER_ID, [str(scope["cluster"].project_id)])

    [card] = overview.representative_traces
    assert card.evidence.judge_reason == LOCAL_REASON
    assert card.evidence.score == pytest.approx(0.6)
    assert card.summary.eval_score == pytest.approx(0.6)


def test_session_evals_from_another_organization_are_left_out(scope):
    session_id = str(uuid.uuid4())
    project_id = str(scope["cluster"].project_id)
    _session_eval(scope["local_config"], session_id, 0.6, LOCAL_REASON)
    _session_eval(scope["other_config"], session_id, 0.1, OTHER_ORG_REASON)

    judges = feed._session_judges_batch([session_id], project_id=project_id)
    avg = feed._avg_session_eval_score([session_id], project_id=project_id)

    assert judges == {session_id: (LOCAL_REASON, pytest.approx(0.6))}
    assert avg == pytest.approx(0.6)


# ---------------------------------------------------------------------------
# A session-target eval issue reads only its own eval
# ---------------------------------------------------------------------------

SESSION_ID = str(uuid.uuid4())
REP_TRACE = str(uuid.uuid4())


@pytest.fixture
def session_eval_issue(scope, organization, workspace):
    """Eval A's session issue; the same session also fails eval B (lower),
    and its rep trace carries a span eval of a third config C."""
    project = scope["cluster"].project
    config_a = _eval_config(project, organization, workspace, "Eval A")
    config_b = _eval_config(project, organization, workspace, "Eval B")
    config_c = _eval_config(project, organization, workspace, "Eval C")
    _session_eval(config_a, SESSION_ID, 0.6, "A-reason")
    _session_eval(config_b, SESSION_ID, 0.1, "B-reason")
    _trace_eval(config_c, 0.9, "C-reason", trace_id=REP_TRACE)
    cluster = TraceErrorGroup.objects.create(
        project=project,
        cluster_id="E-SESSION-A",
        target_type="error_feed",
        source=ClusterSource.EVAL,
        error_type="eval",
        issue_group=config_a.name,
        eval_target_type=EvalTargetType.SESSION,
        eval_config=config_a,
    )
    ErrorClusterTraces.objects.create(cluster=cluster, trace_session_id=SESSION_ID)
    return cluster


def test_session_judge_reads_only_the_issue_eval(session_eval_issue):
    project_id = str(session_eval_issue.project_id)
    rows_q = feed.eval_issue_rows_q(session_eval_issue)

    scoped = feed._session_judges_batch(
        [SESSION_ID], project_id=project_id, rows_q=rows_q
    )
    scoped_avg = feed._avg_session_eval_score(
        [SESSION_ID], project_id=project_id, rows_q=rows_q
    )
    unscoped = feed._session_judges_batch([SESSION_ID], project_id=project_id)
    unscoped_avg = feed._avg_session_eval_score([SESSION_ID], project_id=project_id)

    assert scoped == {SESSION_ID: ("A-reason", pytest.approx(0.6))}
    assert scoped_avg == pytest.approx(0.6)
    assert unscoped == {SESSION_ID: ("B-reason", pytest.approx(0.1))}
    assert unscoped_avg == pytest.approx(0.35)


def test_session_eval_issue_scores_agree_across_tabs(session_eval_issue, no_clickhouse):
    cluster = session_eval_issue
    project_id = str(cluster.project_id)

    with (
        patch.object(
            feed, "_session_traces_map", return_value={SESSION_ID: [REP_TRACE]}
        ),
        patch.object(feed, "_fetch_latest_trace_id_batch", return_value={}),
    ):
        overview = feed.get_overview(cluster.cluster_id, [project_id])
        tab = feed.get_traces_tab(cluster.cluster_id, [project_id])
        metrics = feed._fetch_trend_metrics(cluster.cluster_id, project_id, days=14)
        meta = feed._fetch_sidebar_ai_metadata(
            cluster, [REP_TRACE], session_ids=[SESSION_ID]
        )
        trends = feed._fetch_score_trends(cluster, 14, project_id=project_id)

    [card] = overview.representative_traces
    assert card.evidence.judge_reason == "A-reason"
    assert card.evidence.score == pytest.approx(0.6)
    assert card.summary.eval_score == pytest.approx(0.6)
    assert [row.score for row in tab.traces] == [pytest.approx(0.6)]
    assert tab.aggregates.avg_score == pytest.approx(0.6)
    score = next(m for m in metrics if m.label == "Avg eval score")
    assert score.value == "0.60"
    assert meta.eval_score == pytest.approx(0.6)
    assert [t.label for t in trends] == ["Eval A"]


ROOTLESS_TRACE = str(uuid.uuid4())


def _members_with_rootless(trace_ids, *_args, include_unavailable=False, **_kwargs):
    """``_resolve_member_traces`` stand-in: ``ROOTLESS_TRACE`` has no CH root
    span, so a legacy issue lists no row for it."""
    return {
        str(t): feed._CHTraceShim(str(t), None)
        for t in trace_ids
        if include_unavailable or str(t) != ROOTLESS_TRACE
    }


def test_traces_tab_and_sidebar_score_a_rootless_member_alike(scope, no_clickhouse):
    """A legacy member with no root span gets no Traces tab row, but its eval
    still counts in the issue-wide score on the tab and in the sidebar."""
    cluster = scope["cluster"]
    project_id = str(cluster.project_id)
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=ROOTLESS_TRACE)
    _trace_eval(scope["local_config"], 0.6, LOCAL_REASON)
    _trace_eval(scope["local_config"], 0.2, LOCAL_REASON, trace_id=ROOTLESS_TRACE)

    with patch.object(
        feed, "_resolve_member_traces", side_effect=_members_with_rootless
    ):
        tab = feed.get_traces_tab(CLUSTER_ID, [project_id])
        sidebar = feed.get_sidebar(CLUSTER_ID, [project_id])

    assert [row.id for row in tab.traces] == [SHARED_TRACE]
    assert tab.aggregates.total_traces == 1
    assert tab.aggregates.avg_score == pytest.approx(0.4)
    assert sidebar.ai_metadata.eval_score == tab.aggregates.avg_score


def test_traces_tab_and_sidebar_score_a_traceless_session_alike(
    session_eval_issue, no_clickhouse
):
    """A session member with no trace gets no Traces tab row, but its
    session-target eval still counts on the tab and in the sidebar."""
    cluster = session_eval_issue
    project_id = str(cluster.project_id)
    traceless_session = str(uuid.uuid4())
    config_a = cluster.eval_config
    _session_eval(config_a, traceless_session, 0.2, "A-reason")
    ErrorClusterTraces.objects.create(
        cluster=cluster, trace_session_id=traceless_session
    )

    with (
        patch.object(
            feed, "_session_traces_map", return_value={SESSION_ID: [REP_TRACE]}
        ),
        patch.object(feed, "_fetch_latest_trace_id_batch", return_value={}),
    ):
        tab = feed.get_traces_tab(cluster.cluster_id, [project_id])
        sidebar = feed.get_sidebar(cluster.cluster_id, [project_id])

    assert [row.id for row in tab.traces] == [REP_TRACE]
    assert tab.aggregates.total_traces == 1
    assert tab.aggregates.avg_score == pytest.approx(0.4)
    assert sidebar.ai_metadata.eval_score == tab.aggregates.avg_score


def test_eval_reads_without_a_project_return_nothing(both_evals):
    assert feed.trace_judge(SHARED_TRACE, None) == (None, None)
    assert feed._trace_judges_batch([SHARED_TRACE], project_id=None) == {}
    assert feed._get_trace_scores_batch([SHARED_TRACE], project_id=None) == {}


def test_linear_ticket_carries_only_the_local_eval_reasoning(only_other_org_eval):
    cluster = only_other_org_eval["cluster"]

    without_local = _build_issue_description(cluster, trace_id=SHARED_TRACE)
    _trace_eval(only_other_org_eval["local_config"], 0.6, LOCAL_REASON)
    with_local = _build_issue_description(cluster, trace_id=SHARED_TRACE)

    assert "## Evaluator reasoning" not in without_local
    assert OTHER_ORG_REASON not in without_local
    assert LOCAL_REASON in with_local
    assert OTHER_ORG_REASON not in with_local


# ---------------------------------------------------------------------------
# Public issue share link (no sign-in)
# ---------------------------------------------------------------------------


def test_public_issue_link_shows_only_the_local_eval(
    api_client, auth_client, both_evals, no_clickhouse, error_feed_licensed
):
    token = _share_issue(auth_client)

    resolved = api_client.get(f"/tracer/shared/{token}/")
    sidebar = api_client.get(
        f"/tracer/shared/{token}/sidebar/", {"trace_id": SHARED_TRACE}
    )

    assert resolved.status_code == status.HTTP_200_OK, resolved.json()
    data = resolved.json()["data"]
    card = _only_card(data["overview"])
    assert card["evidence"]["judge_reason"] == LOCAL_REASON
    assert card["evidence"]["score"] == pytest.approx(0.6)
    assert card["summary"]["eval_score"] == pytest.approx(0.6)
    assert [row["score"] for row in data["traces"]["traces"]] == [pytest.approx(0.6)]
    assert [e["label"] for e in data["sidebar"]["evaluations"]] == ["Local Eval"]

    assert sidebar.status_code == status.HTTP_200_OK, sidebar.json()
    picked = sidebar.json()["result"]
    assert [e["label"] for e in picked["evaluations"]] == ["Local Eval"]
    assert picked["ai_metadata"]["eval_score"] == pytest.approx(0.6)


def test_public_issue_link_shows_no_eval_from_another_organization(
    api_client, auth_client, only_other_org_eval, no_clickhouse, error_feed_licensed
):
    token = _share_issue(auth_client)

    resolved = api_client.get(f"/tracer/shared/{token}/")
    sidebar = api_client.get(
        f"/tracer/shared/{token}/sidebar/", {"trace_id": SHARED_TRACE}
    )

    assert resolved.status_code == status.HTTP_200_OK, resolved.json()
    data = resolved.json()["data"]
    card = _only_card(data["overview"])
    assert card["evidence"]["judge_reason"] is None
    assert card["evidence"]["score"] is None
    assert card["summary"]["eval_score"] is None
    assert [row["score"] for row in data["traces"]["traces"]] == [None]
    assert data["sidebar"]["evaluations"] == []
    assert data["sidebar"]["ai_metadata"]["eval_score"] is None

    assert sidebar.status_code == status.HTTP_200_OK, sidebar.json()
    picked = sidebar.json()["result"]
    assert picked["evaluations"] == []
    assert picked["ai_metadata"]["eval_score"] is None
