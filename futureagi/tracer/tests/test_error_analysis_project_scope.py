"""Error analysis reads stay in the caller's project.

Trace ids are chosen by the client, so one trace id can have error analyses in
projects of two organizations. The ``TraceErrorAnalysisDB`` readers that look
up analyses, details, annotations or cluster traces by trace id or cluster id
(``get_error_details_for_traces``, ``get_analyses_for_traces``,
``get_analysis_by_trace_id``, ``get_cluster_trace_ids``,
``ingest_trace_error_embeddings``, ``get_error_annotations_for_trace``) take
the project (or the caller's project ids) and return only that project's rows;
without one they return nothing.

Data shape: ``Trace`` has a UUID primary key, so Postgres holds one ``Trace``
row per id; it sits in organization A's project. ``TraceErrorAnalysis.trace``
is declared with ``db_constraint=False`` and the analysis carries its own
``project`` foreign key, so organization B's project can hold an analysis (and
its details) for the same trace id. The readers do not join ``trace``, so an
analysis is found whether or not a PG ``Trace`` row exists; collector traces
live in ClickHouse only and have none (see the ClickHouse-only tests at the
end). In each test the other organization's analysis is made the newest, so
a lookup by trace id alone (``.first()`` or ``distinct("trace_id")``) would
land on it.

Error annotations are ``Score`` rows: ``Score.trace`` is also declared with
``db_constraint=False`` and ``tracer_project_id`` is a plain nullable UUID, so
each organization can hold scores pinned to its project, and unpinned ones, on
the same trace id.

All data is synthetic. These run on the real database.
"""

import sys
import uuid
from datetime import timedelta
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from ai_tools.base import ToolContext
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    restored_workspace_context,
)
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.models.trace_error_analysis import (
    ErrorClusterTraces,
    TraceErrorAnalysis,
    TraceErrorDetail,
    TraceErrorGroup,
)
from tracer.queries.error_analysis import TraceErrorAnalysisDB

MARKERS = {
    "a": {
        "root_cause": "alpha-root-cause",
        "recommendation": "alpha-recommendation",
        "evidence": "alpha-evidence-snippet",
        "insights": "alpha-insights",
        "score": 1.5,
    },
    "b": {
        "root_cause": "bravo-root-cause",
        "recommendation": "bravo-recommendation",
        "evidence": "bravo-evidence-snippet",
        "insights": "bravo-insights",
        "score": 4.5,
    },
}


@pytest.fixture(autouse=True)
def _error_feed_entitled(monkeypatch):
    """The license gate is outside this check; keep it open."""
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *a, **k: None)


def _make_project(organization, workspace, user, name):
    return Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        user=user,
        model_type="GenerativeLLM",
        trace_type="observe",
    )


def _make_analysis(trace_id, project, side):
    marker = MARKERS[side]
    analysis = TraceErrorAnalysis.objects.create(
        trace_id=trace_id,
        project=project,
        overall_score=marker["score"],
        factual_grounding_score=marker["score"],
        total_errors=1,
        recommended_priority="HIGH",
        insights=marker["insights"],
    )
    TraceErrorDetail.objects.create(
        analysis=analysis,
        error_id=f"E00{side}",
        cluster_id="C01",
        category="Tool & System Failures > Setup Errors > Tool Missing",
        impact="HIGH",
        evidence_snippets=[marker["evidence"]],
        root_causes=[marker["root_cause"]],
        recommendation=marker["recommendation"],
    )
    return analysis


def _make_cluster(project, cluster_id, trace_id):
    now = timezone.now()
    cluster = TraceErrorGroup.objects.create(
        project=project,
        cluster_id=cluster_id,
        error_type="Tool & System Failures > Setup Errors > Tool Missing",
        combined_impact="HIGH",
        error_count=1,
        first_seen=now - timedelta(days=1),
        last_seen=now,
    )
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
    return cluster


def _make_newest(analysis):
    TraceErrorAnalysis.objects.filter(pk=analysis.pk).update(
        analysis_date=timezone.now() + timedelta(hours=1)
    )


@pytest.fixture
def two_orgs(organization, user, workspace):
    """Organization A (the default test fixtures) and organization B, each
    with a project holding an analysis and a detail for the same trace id,
    and an error cluster containing that trace."""
    org_b = Organization.objects.create(name="Scope Org B")
    user_b = User.objects.create_user(
        email=f"scope-b-{uuid.uuid4().hex[:8]}@example.com",
        name="Scope User B",
        organization=org_b,
        organization_role=OrganizationRoles.OWNER,
    )
    workspace_b = Workspace.objects.create(
        name="Scope Workspace B",
        organization=org_b,
        is_default=True,
        is_active=True,
        created_by=user_b,
    )
    project_a = _make_project(organization, workspace, user, "Scope Project A")
    project_b = _make_project(org_b, workspace_b, user_b, "Scope Project B")

    trace = Trace.objects.create(
        project=project_a,
        name="shared-trace",
        metadata={"key": "value"},
        input={"prompt": "synthetic"},
        output={"response": "synthetic"},
        tags=["test"],
    )
    trace_id = str(trace.id)
    analyses = {
        "a": _make_analysis(trace_id, project_a, "a"),
        "b": _make_analysis(trace_id, project_b, "b"),
    }
    clusters = {
        "a": _make_cluster(project_a, "KSCOPEA1", trace_id),
        "b": _make_cluster(project_b, "KSCOPEB1", trace_id),
    }
    contexts = {
        "a": ToolContext(user=user, organization=organization, workspace=workspace),
        "b": ToolContext(user=user_b, organization=org_b, workspace=workspace_b),
    }
    return {
        "trace_id": trace_id,
        "projects": {"a": project_a, "b": project_b},
        "analyses": analyses,
        "clusters": clusters,
        "contexts": contexts,
        "workspace_a": workspace,
    }


def _other(side):
    return "b" if side == "a" else "a"


def _marker_texts(side):
    marker = MARKERS[side]
    return [
        marker["root_cause"],
        marker["recommendation"],
        marker["evidence"],
        marker["insights"],
    ]


# ---------------------------------------------------------------------------
# Readers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("side", ["a", "b"])
def test_error_details_for_traces_stay_in_the_project(two_orgs, side):
    _make_newest(two_orgs["analyses"][_other(side)])
    project_id = two_orgs["projects"][side].id

    details = list(
        TraceErrorAnalysisDB().get_error_details_for_traces(
            [two_orgs["trace_id"]], project_id=project_id
        )
    )

    assert len(details) == 1
    assert details[0].analysis_id == two_orgs["analyses"][side].id
    assert details[0].root_causes == [MARKERS[side]["root_cause"]]


@pytest.mark.parametrize("side", ["a", "b"])
def test_analyses_for_traces_pick_the_projects_own_row(two_orgs, side):
    _make_newest(two_orgs["analyses"][_other(side)])
    project_id = two_orgs["projects"][side].id

    analyses = list(
        TraceErrorAnalysisDB().get_analyses_for_traces(
            [two_orgs["trace_id"]], project_id=project_id
        )
    )

    assert [a.id for a in analyses] == [two_orgs["analyses"][side].id]


@pytest.mark.parametrize("side", ["a", "b"])
def test_analysis_by_trace_id_stays_in_the_project_ids(two_orgs, side):
    _make_newest(two_orgs["analyses"][_other(side)])
    project_ids = [str(two_orgs["projects"][side].id)]

    analysis = TraceErrorAnalysisDB().get_analysis_by_trace_id(
        two_orgs["trace_id"], project_ids=project_ids
    )

    assert analysis is not None
    assert analysis.id == two_orgs["analyses"][side].id


@pytest.mark.parametrize("side", ["a", "b"])
def test_cluster_trace_ids_stay_in_the_project(two_orgs, side):
    """Cluster ids are unique only per project: the same id in both projects
    returns only the asked project's traces."""
    own_project = two_orgs["projects"][side]
    other_project = two_orgs["projects"][_other(side)]
    own_trace_id = str(uuid.uuid4())
    other_trace_id = str(uuid.uuid4())
    _make_cluster(own_project, "KSHARED1", own_trace_id)
    _make_cluster(other_project, "KSHARED1", other_trace_id)

    trace_ids = TraceErrorAnalysisDB().get_cluster_trace_ids(
        "KSHARED1", project_id=own_project.id
    )

    assert [str(tid) for tid in trace_ids] == [own_trace_id]


@pytest.fixture
def embedding_stubs(monkeypatch):
    """Stand-ins for the lazy clusterer and embedding imports, so ingest reads
    the real database without loading models or ClickHouse."""
    embedded_texts = []

    class FakeClusterer:
        table_name = "synthetic_error_embeddings"

        def _build_embedding_text_from_detail(self, detail):
            return " ".join([*detail.root_causes, detail.recommendation or ""])

        def _normalize_category_family(self, category):
            return "synthetic-family"

    def text_model(text):
        embedded_texts.append(text)
        return [0.1, 0.2, 0.3]

    cluster_name = "ee.agenthub.traceerroragent.error_cluster"
    cluster_module = ModuleType(cluster_name)
    cluster_module.ErrorEmbeddingClusterer = FakeClusterer
    manager_name = "agentic_eval.core.embeddings.embedding_manager"
    manager_module = ModuleType(manager_name)
    manager = MagicMock()
    manager_module.EmbeddingManager = MagicMock(return_value=manager)
    manager_module.model_manager = SimpleNamespace(text_model=text_model)
    monkeypatch.setitem(sys.modules, cluster_name, cluster_module)
    monkeypatch.setitem(sys.modules, manager_name, manager_module)
    monkeypatch.setattr(
        TraceErrorAnalysisDB,
        "_embedding_exists_for_detail",
        lambda self, error_detail_id, table_name, *, project_id: False,
    )
    return SimpleNamespace(texts=embedded_texts, db_client=manager.db_client)


@pytest.mark.parametrize("side", ["a", "b"])
def test_ingest_embeddings_embed_only_the_projects_details(
    two_orgs, embedding_stubs, side
):
    _make_newest(two_orgs["analyses"][_other(side)])
    project_id = two_orgs["projects"][side].id
    own_detail = two_orgs["analyses"][side].error_details.get()

    count = TraceErrorAnalysisDB().ingest_trace_error_embeddings(
        two_orgs["trace_id"], project_id=project_id
    )

    assert count == 1
    upsert = embedding_stubs.db_client.bulk_upsert_vectors
    upsert.assert_called_once()
    kwargs = upsert.call_args.kwargs
    assert kwargs["eval_id"] == str(project_id)
    metadata = kwargs["metadata_list"]
    assert [m["error_detail_pk"] for m in metadata] == [str(own_detail.id)]
    assert [m["project_id"] for m in metadata] == [str(project_id)]
    assert len(embedding_stubs.texts) == 1
    assert MARKERS[side]["root_cause"] in embedding_stubs.texts[0]
    for text in _marker_texts(_other(side)):
        assert text not in embedding_stubs.texts[0]


def test_embedding_check_reads_only_the_projects_embeddings(monkeypatch):
    """The table is sorted by ``eval_id``, which holds the project id: the check
    must name it, or it reads every project's embeddings."""
    from agentic_eval.core.database import ch_vector

    vector_db = MagicMock()
    vector_db.return_value.execute_read.return_value = [(1,)]
    monkeypatch.setattr(ch_vector, "ClickHouseVectorDB", vector_db)
    detail_id, project_id = uuid.uuid4(), uuid.uuid4()

    assert TraceErrorAnalysisDB()._embedding_exists_for_detail(
        detail_id, "error_embeddings", project_id=project_id
    )

    sql, params = vector_db.return_value.execute_read.call_args.args
    assert "eval_id = %(project_id)s" in sql
    assert params == {"project_id": str(project_id), "detail_id": str(detail_id)}


def _make_error_score(trace, project, pinned_to, name):
    """An error-labelled score on ``trace`` in ``project``'s organization and
    workspace, pinned to ``pinned_to`` (a project id, or None for unpinned)."""
    label = AnnotationsLabels.objects.create(
        name=f"error-{name}",
        type="text",
        organization=project.organization,
        workspace=project.workspace,
        project=project,
    )
    return Score.no_workspace_objects.create(
        source_type="trace",
        trace=trace,
        label=label,
        value={"value": name},
        organization=project.organization,
        workspace=project.workspace,
        tracer_project_id=pinned_to,
    )


@pytest.mark.parametrize("side", ["a", "b"])
def test_error_annotations_for_trace_stay_in_the_project(
    two_orgs, organization, user, side
):
    """Scores on the shared trace: pinned to each project, unpinned in each
    organization, and pinned to a sibling project in organization A. Only the
    asked project's pinned scores and its organization's unpinned scores come
    back."""
    trace = Trace.no_workspace_objects.get(id=two_orgs["trace_id"])
    projects = two_orgs["projects"]
    sibling = _make_project(
        organization, two_orgs["workspace_a"], user, "Scope Sibling A"
    )
    scores = {}
    for s in ("a", "b"):
        project = projects[s]
        scores[f"{s}-pinned"] = _make_error_score(
            trace, project, project.id, f"{s}-pinned"
        )
        scores[f"{s}-unpinned"] = _make_error_score(
            trace, project, None, f"{s}-unpinned"
        )
    scores["a-sibling"] = _make_error_score(
        trace, projects["a"], sibling.id, "a-sibling"
    )
    # Background callers run without a workspace context; clear the fixtures'
    # one so only the reader's own filter decides.
    clear_workspace_context()

    found = TraceErrorAnalysisDB().get_error_annotations_for_trace(
        trace, project_id=projects[side].id
    )

    assert {score.id for score in found} == {
        scores[f"{side}-pinned"].id,
        scores[f"{side}-unpinned"].id,
    }


def test_analysis_project_ids_follow_organization_and_workspace(
    two_orgs, organization, user
):
    workspace_a = two_orgs["workspace_a"]
    project_a = two_orgs["projects"]["a"]
    legacy = _make_project(organization, workspace_a, user, "Scope Legacy")
    Project.no_workspace_objects.filter(id=legacy.id).update(workspace=None)
    other_workspace = Workspace.objects.create(
        name="Scope Other Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    in_other = _make_project(organization, other_workspace, user, "Scope Other")
    db = TraceErrorAnalysisDB()

    from_default = set(
        db.get_analysis_project_ids(organization.id, workspace_id=workspace_a.id)
    )
    from_other = set(
        db.get_analysis_project_ids(organization.id, workspace_id=other_workspace.id)
    )
    whole_org = set(db.get_analysis_project_ids(organization.id))

    project_b_id = str(two_orgs["projects"]["b"].id)
    # Default workspace: its own projects and the no-workspace one.
    assert {str(project_a.id), str(legacy.id)} <= from_default
    assert str(in_other.id) not in from_default
    # Any other workspace: only its own projects.
    assert from_other == {str(in_other.id)}
    # No workspace: the whole organization, never another organization.
    assert {str(project_a.id), str(legacy.id), str(in_other.id)} <= whole_org
    assert project_b_id not in from_default | from_other | whole_org
    assert db.get_analysis_project_ids(None) == []


# ---------------------------------------------------------------------------
# Missing scope
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("missing", [None, ""])
def test_missing_scope_returns_nothing_without_a_read(
    two_orgs, django_assert_num_queries, missing
):
    db = TraceErrorAnalysisDB()
    trace_id = two_orgs["trace_id"]
    trace = Trace.no_workspace_objects.get(id=trace_id)

    with django_assert_num_queries(0):
        details = db.get_error_details_for_traces([trace_id], project_id=missing)
        assert list(details) == []
        assert list(db.get_analyses_for_traces([trace_id], project_id=missing)) == []
        assert db.get_analysis_by_trace_id(trace_id, project_ids=[]) is None
        assert db.get_cluster_trace_ids("KSCOPEA1", project_id=missing) == []
        assert db.get_cluster_with_access_check("KSCOPEA1", missing) is None
        assert (
            db.get_cluster_with_access_check(
                missing, two_orgs["projects"]["a"].organization_id
            )
            is None
        )
        assert db.ingest_trace_error_embeddings(trace_id, project_id=missing) == 0
        assert list(db.get_error_annotations_for_trace(trace, project_id=missing)) == []


# ---------------------------------------------------------------------------
# analyze_error_cluster
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("side", ["a", "b"])
def test_analyze_error_cluster_returns_only_the_clusters_project(two_orgs, side):
    from ai_tools.tools.tracing.analyze_error_cluster import AnalyzeErrorClusterTool

    _make_newest(two_orgs["analyses"][_other(side)])
    cluster = two_orgs["clusters"][side]

    result = AnalyzeErrorClusterTool().run(
        {"cluster_id": cluster.cluster_id}, two_orgs["contexts"][side]
    )

    assert not result.is_error, result.content
    data_text = str(result.data)
    for text in _marker_texts(_other(side)):
        assert text not in result.content
        assert text not in data_text
    assert MARKERS[side]["root_cause"] in result.content
    assert MARKERS[side]["recommendation"] in result.content
    assert result.data["traces_analyzed"] == 1
    assert result.data["total_errors"] == 1
    assert result.data["score_avg"] == MARKERS[side]["score"]
    assert result.data["top_root_causes"] == [
        {"cause": MARKERS[side]["root_cause"], "count": 1}
    ]
    assert result.data["top_recommendations"] == [
        {"recommendation": MARKERS[side]["recommendation"], "count": 1}
    ]
    assert [t["score"] for t in result.data["traces"]] == [MARKERS[side]["score"]]


def test_analyze_error_cluster_of_another_org_is_not_found(two_orgs):
    from ai_tools.tools.tracing.analyze_error_cluster import AnalyzeErrorClusterTool

    result = AnalyzeErrorClusterTool().run(
        {"cluster_id": two_orgs["clusters"]["a"].cluster_id},
        two_orgs["contexts"]["b"],
    )

    assert result.is_error
    assert result.error_code == "NOT_FOUND"
    for text in _marker_texts("a"):
        assert text not in result.content


@pytest.mark.parametrize("side", ["a", "b"])
def test_cluster_lookup_returns_each_orgs_cluster_when_cluster_id_collides(
    two_orgs, side
):
    """When two organizations hold the same cluster_id, each resolves its own."""
    from ai_tools.tools.tracing.analyze_error_cluster import AnalyzeErrorClusterTool

    trace_id = two_orgs["trace_id"]
    shared_clusters = {
        "a": _make_cluster(two_orgs["projects"]["a"], "KSHARED1", trace_id),
        "b": _make_cluster(two_orgs["projects"]["b"], "KSHARED1", trace_id),
    }
    ctx = two_orgs["contexts"][side]
    clear_workspace_context()

    found = TraceErrorAnalysisDB().get_cluster_with_access_check(
        "KSHARED1",
        ctx.organization_id,
        workspace_id=ctx.workspace_id,
    )
    assert found is not None
    assert found.id == shared_clusters[side].id
    assert found.project_id == two_orgs["projects"][side].id

    result = AnalyzeErrorClusterTool().run({"cluster_id": "KSHARED1"}, ctx)
    assert not result.is_error, result.content
    data_text = str(result.data)
    for text in _marker_texts(_other(side)):
        assert text not in result.content
        assert text not in data_text
    assert MARKERS[side]["root_cause"] in result.content
    assert MARKERS[side]["recommendation"] in result.content


def test_cluster_lookup_scopes_by_workspace_within_organization(
    two_orgs, organization, user
):
    """Cluster lookup filters by workspace in the query itself, isolating
    sibling workspaces while preserving default-workspace legacy access."""
    from ai_tools.tools.tracing.analyze_error_cluster import AnalyzeErrorClusterTool

    trace_id = two_orgs["trace_id"]
    workspace_a = two_orgs["workspace_a"]
    project_a = two_orgs["projects"]["a"]

    legacy = _make_project(organization, workspace_a, user, "Cluster Legacy")
    Project.no_workspace_objects.filter(id=legacy.id).update(workspace=None)

    workspace_2 = Workspace.objects.create(
        name="Cluster Workspace 2",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    workspace_3 = Workspace.objects.create(
        name="Cluster Workspace 3",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    inactive_ws = Workspace.objects.create(
        name="Cluster Workspace Inactive",
        organization=organization,
        is_default=False,
        is_active=False,
        created_by=user,
    )
    project_2 = _make_project(organization, workspace_2, user, "Cluster Proj 2")
    project_3 = _make_project(organization, workspace_3, user, "Cluster Proj 3")
    project_inactive = _make_project(
        organization, inactive_ws, user, "Cluster Proj Inactive"
    )
    deleted_project = _make_project(organization, workspace_a, user, "Cluster Deleted")
    _make_analysis(trace_id, project_2, "b")

    cluster_def = _make_cluster(project_a, "KWS_DEF", trace_id)
    cluster_leg = _make_cluster(legacy, "KWS_LEG", trace_id)
    cluster_ws2 = _make_cluster(project_2, "KWS_TWO", trace_id)
    cluster_ws3 = _make_cluster(project_3, "KWS_THR", trace_id)
    cluster_same_a = _make_cluster(project_a, "KWS_SAME", trace_id)
    cluster_same_2 = _make_cluster(project_2, "KWS_SAME", trace_id)
    cluster_same_3 = _make_cluster(project_3, "KWS_SAME", trace_id)
    _make_cluster(project_inactive, "KWS_INA", trace_id)
    _make_cluster(deleted_project, "KWS_DEL", trace_id)
    Project.no_workspace_objects.filter(id=deleted_project.id).update(deleted=True)

    db = TraceErrorAnalysisDB()
    clear_workspace_context()

    # Default workspace sees its own and legacy no-workspace clusters, not siblings.
    found_def = db.get_cluster_with_access_check(
        "KWS_DEF", organization.id, workspace_id=workspace_a.id
    )
    found_leg = db.get_cluster_with_access_check(
        "KWS_LEG", organization.id, workspace_id=workspace_a.id
    )
    found_same_a = db.get_cluster_with_access_check(
        "KWS_SAME", organization.id, workspace_id=workspace_a.id
    )
    assert found_def is not None and found_def.id == cluster_def.id
    assert found_leg is not None and found_leg.id == cluster_leg.id
    assert found_same_a is not None and found_same_a.id == cluster_same_a.id
    assert (
        db.get_cluster_with_access_check(
            "KWS_TWO", organization.id, workspace_id=workspace_a.id
        )
        is None
    )
    assert (
        db.get_cluster_with_access_check(
            "KWS_THR", organization.id, workspace_id=workspace_a.id
        )
        is None
    )

    # Non-default workspaces see only their own clusters, never default or siblings.
    found_ws2 = db.get_cluster_with_access_check(
        "KWS_TWO", organization.id, workspace_id=workspace_2.id
    )
    found_same_2 = db.get_cluster_with_access_check(
        "KWS_SAME", organization.id, workspace_id=workspace_2.id
    )
    found_same_3 = db.get_cluster_with_access_check(
        "KWS_SAME", organization.id, workspace_id=workspace_3.id
    )
    assert found_ws2 is not None and found_ws2.id == cluster_ws2.id
    assert found_same_2 is not None and found_same_2.id == cluster_same_2.id
    assert found_same_3 is not None and found_same_3.id == cluster_same_3.id
    for denied_id in ("KWS_DEF", "KWS_LEG", "KWS_THR"):
        assert (
            db.get_cluster_with_access_check(
                denied_id, organization.id, workspace_id=workspace_2.id
            )
            is None
        )
    assert (
        db.get_cluster_with_access_check(
            "KWS_TWO", organization.id, workspace_id=workspace_3.id
        )
        is None
    )

    # Cross-org workspace, inactive workspace, and deleted project fail closed.
    org_b_workspace_id = two_orgs["contexts"]["b"].workspace_id
    assert (
        db.get_cluster_with_access_check(
            "KWS_DEF", organization.id, workspace_id=org_b_workspace_id
        )
        is None
    )
    assert (
        db.get_cluster_with_access_check(
            "KWS_INA", organization.id, workspace_id=inactive_ws.id
        )
        is None
    )
    assert (
        db.get_cluster_with_access_check(
            "KWS_DEL", organization.id, workspace_id=workspace_a.id
        )
        is None
    )

    # Unmarked no-workspace caller stays inside the organization.
    found_whole_org = db.get_cluster_with_access_check("KWS_THR", organization.id)
    assert found_whole_org is not None and found_whole_org.id == cluster_ws3.id
    assert (
        db.get_cluster_with_access_check(
            two_orgs["clusters"]["b"].cluster_id, organization.id
        )
        is None
    )

    # End-to-end tool enforcement across sibling workspaces and collisions.
    ctx_ws2 = ToolContext(user=user, organization=organization, workspace=workspace_2)
    denied_def = AnalyzeErrorClusterTool().run({"cluster_id": "KWS_DEF"}, ctx_ws2)
    assert denied_def.is_error and denied_def.error_code == "NOT_FOUND"
    denied_ws3 = AnalyzeErrorClusterTool().run({"cluster_id": "KWS_THR"}, ctx_ws2)
    assert denied_ws3.is_error and denied_ws3.error_code == "NOT_FOUND"

    res_ws2 = AnalyzeErrorClusterTool().run({"cluster_id": "KWS_SAME"}, ctx_ws2)
    assert not res_ws2.is_error, res_ws2.content
    assert MARKERS["b"]["root_cause"] in res_ws2.content
    assert MARKERS["a"]["root_cause"] not in res_ws2.content

    res_ws_a = AnalyzeErrorClusterTool().run(
        {"cluster_id": "KWS_SAME"}, two_orgs["contexts"]["a"]
    )
    assert not res_ws_a.is_error, res_ws_a.content
    assert MARKERS["a"]["root_cause"] in res_ws_a.content
    assert MARKERS["b"]["root_cause"] not in res_ws_a.content

    # Unmarked no-workspace tool context succeeds without crashing on workspace_id.
    ctx_no_ws = ToolContext(user=user, organization=organization, workspace=None)
    res_no_ws = AnalyzeErrorClusterTool().run({"cluster_id": "KWS_TWO"}, ctx_no_ws)
    assert not res_no_ws.is_error, res_no_ws.content
    assert MARKERS["b"]["root_cause"] in res_no_ws.content


def test_cluster_lookup_withholds_rows_when_no_workspace_access_bound(
    two_orgs, organization, user, django_assert_num_queries
):
    from ai_tools.tools.tracing.analyze_error_cluster import AnalyzeErrorClusterTool

    cluster_id = two_orgs["clusters"]["a"].cluster_id
    db = TraceErrorAnalysisDB()

    with restored_workspace_context(
        workspace=None, organization=organization, no_workspace_access=True
    ):
        with django_assert_num_queries(0):
            assert (
                db.get_cluster_with_access_check(
                    cluster_id, organization.id, workspace_id=None
                )
                is None
            )

        ctx_no_ws = ToolContext(user=user, organization=organization, workspace=None)
        result = AnalyzeErrorClusterTool().run({"cluster_id": cluster_id}, ctx_no_ws)
        assert result.is_error
        assert result.error_code == "NOT_FOUND"


# ---------------------------------------------------------------------------
# Trace error analysis endpoint
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.api
def test_trace_error_analysis_endpoint_returns_the_callers_analysis(
    two_orgs, auth_client
):
    """The caller is in organization A; organization B's analysis of the same
    trace id is the newest and is not returned."""
    _make_newest(two_orgs["analyses"]["b"])

    response = auth_client.get(f"/tracer/trace-error-analysis/{two_orgs['trace_id']}/")

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    result = body.get("result", body)
    assert result["analysis_exists"] is True
    assert result["analysis_id"] == str(two_orgs["analyses"]["a"].id)
    for text in _marker_texts("b"):
        assert text not in response.content.decode()


# ---------------------------------------------------------------------------
# ClickHouse-only traces (no PG Trace row)
# ---------------------------------------------------------------------------


@pytest.fixture
def ch_only(two_orgs):
    """An analysis and a detail in organization A's project for a collector
    trace id. fi-collector writes spans to ClickHouse only, so there is no PG
    ``Trace`` row for it; Falcon's submit_trace_finding still saves the
    analysis under that trace id."""
    trace_id = str(uuid.uuid4())
    assert not Trace.no_workspace_objects.filter(id=trace_id).exists()
    project = two_orgs["projects"]["a"]
    analysis = _make_analysis(trace_id, project, "a")
    return SimpleNamespace(
        trace_id=trace_id,
        project=project,
        analysis=analysis,
        detail=analysis.error_details.get(),
        context=two_orgs["contexts"]["a"],
    )


def test_ch_only_trace_analysis_is_found_by_the_readers(ch_only):
    db = TraceErrorAnalysisDB()
    project_id = ch_only.project.id

    analysis = db.get_analysis_by_trace_id(
        ch_only.trace_id, project_ids=[str(project_id)]
    )
    analyses = list(
        db.get_analyses_for_traces([ch_only.trace_id], project_id=project_id)
    )
    details = list(
        db.get_error_details_for_traces([ch_only.trace_id], project_id=project_id)
    )

    assert analysis is not None
    assert analysis.id == ch_only.analysis.id
    assert [a.id for a in analyses] == [ch_only.analysis.id]
    assert [d.id for d in details] == [ch_only.detail.id]


def test_ch_only_trace_ingest_embeds_its_details(ch_only, embedding_stubs):
    count = TraceErrorAnalysisDB().ingest_trace_error_embeddings(
        ch_only.trace_id, project_id=ch_only.project.id
    )

    assert count == 1
    upsert = embedding_stubs.db_client.bulk_upsert_vectors
    upsert.assert_called_once()
    metadata = upsert.call_args.kwargs["metadata_list"]
    assert [m["error_detail_pk"] for m in metadata] == [str(ch_only.detail.id)]
    assert [m["trace_id"] for m in metadata] == [ch_only.trace_id]


def test_ch_only_trace_errors_join_error_clusters(ch_only, monkeypatch):
    """New and existing clusters record the trace by id; reading
    ``analysis.trace`` would raise for a trace with no PG row."""
    from tracer.queries import error_clustering

    vector_db = MagicMock()
    vector_db.return_value.execute_read.return_value = []
    monkeypatch.setattr(error_clustering, "ClickHouseVectorDB", vector_db)
    clusterer = MagicMock()
    clusterer._compute_centroid.return_value = [0.1, 0.2, 0.3]
    clusterer._normalize_category_family.return_value = "synthetic-family"
    clustering_db = error_clustering.ErrorClusteringDB()
    project = ch_only.project

    cluster_id = clustering_db.create_new_cluster(
        str(project.id),
        [str(ch_only.detail.id)],
        [[0.1, 0.2, 0.3]],
        "synthetic-family",
        clusterer,
    )

    assert cluster_id is not None
    new_cluster = TraceErrorGroup.objects.get(cluster_id=cluster_id, project=project)
    new_trace_ids = new_cluster.clusters.values_list("trace_id", flat=True)
    assert [str(tid) for tid in new_trace_ids] == [ch_only.trace_id]
    assert new_cluster.unique_traces == 1

    existing = _make_cluster(project, "KCHONLY1", str(uuid.uuid4()))
    clustering_db.add_to_existing_cluster(
        "KCHONLY1", str(ch_only.detail.id), [0.1, 0.2, 0.3], clusterer
    )

    existing.refresh_from_db()
    existing_trace_ids = existing.clusters.values_list("trace_id", flat=True)
    assert ch_only.trace_id in {str(tid) for tid in existing_trace_ids}
    assert existing.unique_traces == 2
    assert ch_only.detail.error_id in existing.error_ids


@pytest.fixture
def centroid_store(monkeypatch):
    """A real ``cluster_centroids`` table whose old versions are never merged."""
    from conftest import _ch_test_native_client, _ch_test_owned_database
    from tracer.queries import error_clustering
    from tracer.services.clickhouse.clustering_tables import ensure_centroid_table

    with (
        _ch_test_owned_database("test_error_centroids_") as database,
        _ch_test_native_client(database=database) as driver,
    ):

        def execute_read(sql, params=None, *, max_result_rows=1_000):
            return driver.execute(
                sql,
                params,
                settings={
                    "max_result_rows": max_result_rows,
                    "result_overflow_mode": "throw",
                },
            )

        store = SimpleNamespace(
            client=driver,
            _is_clustered=lambda: False,
            execute_read=execute_read,
            close=lambda: None,
        )
        ensure_centroid_table(store)
        driver.execute("SYSTEM STOP MERGES cluster_centroids")
        monkeypatch.setattr(error_clustering, "ClickHouseVectorDB", lambda: store)
        yield store


@pytest.mark.integration
def test_error_clusters_use_the_current_centroid(ch_only, centroid_store):
    """Each member adds a row, so the running mean needs the newest one (its
    ``member_count`` is the weight), and only the newest may match a new
    error."""
    from tracer.queries.error_clustering import ErrorClusteringDB

    def running_mean(centroid, vector, count):
        return [
            (old * count + new) / (count + 1)
            for old, new in zip(centroid, vector, strict=True)
        ]

    clusterer = MagicMock()
    clusterer._normalize_category_family.return_value = "synthetic-family"
    clusterer._update_centroid_incremental.side_effect = running_mean
    clustering_db = ErrorClusteringDB()
    _make_cluster(ch_only.project, "KCENTROID", ch_only.trace_id)

    for vector in ([1.0, 0.0], [0.0, 1.0], [0.0, 1.0]):
        clustering_db.add_to_existing_cluster(
            "KCENTROID", str(ch_only.detail.id), vector, clusterer
        )

    versions = centroid_store.client.execute(
        "SELECT member_count, centroid FROM cluster_centroids ORDER BY member_count"
    )
    assert [count for count, _ in versions] == [1, 2, 3]
    assert versions[-1][1] == pytest.approx([1 / 3, 2 / 3])

    clusters = clustering_db.get_existing_cluster_centroids(str(ch_only.project.id))
    (current,) = clusters["synthetic-family"]
    assert (current["cluster_id"], current["count"]) == ("KCENTROID", 3)
    assert current["centroid"] == pytest.approx([1 / 3, 2 / 3])


def test_analyze_error_cluster_reads_ch_only_trace_errors(ch_only):
    from ai_tools.tools.tracing.analyze_error_cluster import AnalyzeErrorClusterTool

    _make_cluster(ch_only.project, "KCHONLY2", ch_only.trace_id)

    result = AnalyzeErrorClusterTool().run({"cluster_id": "KCHONLY2"}, ch_only.context)

    assert not result.is_error, result.content
    assert result.data["traces_analyzed"] == 1
    assert result.data["total_errors"] == 1
    assert MARKERS["a"]["root_cause"] in result.content


@pytest.mark.integration
@pytest.mark.api
def test_trace_error_analysis_endpoint_returns_ch_only_trace_analysis(
    ch_only, auth_client
):
    """The drawer's Error Analysis tab shows findings Falcon saved for a
    collector trace."""
    response = auth_client.get(f"/tracer/trace-error-analysis/{ch_only.trace_id}/")

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    result = body.get("result", body)
    assert result["analysis_exists"] is True
    assert result["analysis_id"] == str(ch_only.analysis.id)
    assert result["trace_id"] == ch_only.trace_id
    assert [e["error_id"] for e in result["errors"]] == [ch_only.detail.error_id]
