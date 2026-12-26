"""Regression tests for cluster-RCA aggregate dominance and degenerate rollups.

Exercises real PostgreSQL ``TraceErrorGroup``, ``ErrorClusterTraces``,
``TraceInvestigationFinding``, and ``CustomEvalConfig`` rows through
``ClusterAnalysisAgent`` (only external ClickHouse/LLM boundaries are stubbed):

  - Uniformly absent / null / sentinel bucket keys (``(no version)``,
    ``(no session)``, ``(none)``, ``(unnamed)``, empty/null) never count as
    dominant dimensions and never trigger fake convergence hard-stops.
  - Real non-absent dominant dimensions still converge as intended.
  - ``aggregate`` rejects a grouping only when it repeats a defining cluster
    value across the full selection. Mixed scanner and eval results and
    ``list(...)`` rollups remain available.
  - Any single-bucket 100% aggregate (built-in or ``attr.<key>``) returns
    ``{"degenerate": True, "information": "none"}`` alongside counts, while
    multi-bucket and partial (<100%) results omit those markers.
"""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from ee.agenthub.cluster_rca.agent import ClusterAnalysisAgent
from ee.agenthub.cluster_rca.tools import (
    ERROR_CODE_INVALID_ARGS,
    ERROR_CODE_UNAVAILABLE,
)
from model_hub.models.ai_model import AIModel
from model_hub.models.evals_metric import EvalTemplate
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger
from tracer.models.project import Project
from tracer.models.trace_error_analysis import (
    ClusterSource,
    ErrorClusterTraces,
    TraceErrorGroup,
)
from tracer.models.trace_investigation import (
    TraceInvestigationFinding,
    TraceInvestigationReport,
)
from tracer.services.clickhouse.span_attribute_lookups import AttributeBucket
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryReadState,
    pinned_read_state,
)


@pytest.fixture
def project(db):
    """Project with cleared workspace context, mirroring production workers."""
    user = User.objects.create_user(
        email=f"rca-agg-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="x",
        name="RCA Agg",
    )
    org = Organization.objects.create(name=f"RCA Org {uuid.uuid4().hex[:6]}")
    ws = Workspace.objects.create(
        name="Default WS",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    proj = Project.objects.create(
        name="RCA Project",
        organization=org,
        workspace=ws,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    clear_workspace_context()
    return proj


def _make_cluster(
    project: Project,
    label: str,
    *,
    source: str = ClusterSource.SCANNER,
    issue_category: str | None = None,
    issue_group: str | None = None,
    fix_layer: str | None = None,
    eval_config: CustomEvalConfig | None = None,
    trace_count: int = 5,
) -> tuple[TraceErrorGroup, list[str]]:
    now = timezone.now()
    cluster = TraceErrorGroup.objects.create(
        project=project,
        cluster_id=label,
        error_type=f"{label}-err",
        source=source,
        issue_category=issue_category,
        issue_group=issue_group,
        fix_layer=fix_layer,
        eval_config=eval_config,
        title=f"{label} title",
        first_seen=now,
        last_seen=now,
        error_count=trace_count,
        unique_traces=trace_count,
    )
    trace_ids: list[str] = []
    for _ in range(trace_count):
        tid = str(uuid.uuid4())
        ErrorClusterTraces.objects.create(cluster=cluster, trace_id=tid)
        trace_ids.append(tid)
    return cluster, trace_ids


def _make_eval_config(project: Project, name: str = "Faithfulness") -> CustomEvalConfig:
    template = EvalTemplate.objects.create(
        name=f"{name} template",
        description="d",
        organization=project.organization,
        workspace=project.workspace,
        config={"type": "pass_fail", "criteria": "c"},
    )
    return CustomEvalConfig.objects.create(
        name=name,
        project=project,
        eval_template=template,
        config={"threshold": 0.8},
        mapping={"input": "input", "output": "output"},
        filters={},
    )


def _add_eval(trace_id: str, config: CustomEvalConfig) -> None:
    EvalLogger.objects.create(
        trace_id=trace_id,
        observation_span_id=f"span-{uuid.uuid4().hex[:8]}",
        custom_eval_config=config,
        target_type="span",
        output_bool=False,
    )


def _add_finding(
    project: Project,
    cluster: TraceErrorGroup,
    trace_id: str,
    *,
    category: str = "Goal Deviation",
    group_label: str = "Tool-related",
    fix_layer: str = "Tools",
) -> TraceInvestigationFinding:
    report = TraceInvestigationReport.objects.create(
        organization=project.organization,
        workspace=project.workspace,
        project=project,
        trace_id=trace_id,
        source="legacy_scan",
        source_record_id=uuid.uuid4(),
        recorded_at=timezone.now(),
        is_current=True,
        execution_status="completed",
        grouping_status="completed",
        has_issues=True,
    )
    return TraceInvestigationFinding.objects.create(
        id=uuid.uuid4(),
        report=report,
        finding_id=f"f-{uuid.uuid4().hex[:6]}",
        ordinal=0,
        cluster=cluster,
        category=category,
        group_label=group_label,
        fix_layer=fix_layer,
        statement="Tool call diverged from plan",
    )


def _make_agent(cluster: TraceErrorGroup, project: Project) -> ClusterAnalysisAgent:
    with (
        patch(
            "ee.agenthub.cluster_rca.agent.build_project_schema_context",
            return_value="",
        ),
        patch(
            "ee.agenthub.cluster_rca.agent.get_gateway_client",
            return_value=object(),
        ),
    ):
        return ClusterAnalysisAgent(
            cluster_id=cluster.cluster_id,
            project_id=str(project.id),
        )


def _tool_call_reply(name: str, args: dict, call_id: str) -> SimpleNamespace:
    call = SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name, arguments=json.dumps(args)),
    )
    message = SimpleNamespace(
        content=None,
        tool_calls=[call],
        model_dump=lambda: {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
            ],
        },
    )
    return SimpleNamespace(
        response=SimpleNamespace(
            choices=[SimpleNamespace(message=message, finish_reason="tool_calls")]
        ),
        cost_usd=0.0,
    )


@pytest.mark.django_db
class TestAbsentBucketDominance:
    """Absent/sentinel bucket keys must never count toward convergence."""

    @pytest.mark.parametrize(
        "absent_key",
        [
            "(no version)",
            "(no session)",
            "(none)",
            "(unnamed)",
            "(empty)",
            "(null)",
            "(unknown)",
            "",
            "   ",
            None,
            "None",
            "null",
        ],
    )
    def test_absent_sentinel_keys_never_record_dominance(self, project, absent_key):
        cluster, _ = _make_cluster(project, "E-ABSENT01", source=ClusterSource.EVAL)
        agent = _make_agent(cluster, project)

        agent._record_dominant_dimension(
            "version",
            {
                "buckets": [{"key": absent_key, "count": 25, "pct": 100.0}],
                "total": 25,
                "group_by": "version",
                "metric": "trace_count",
            },
        )
        assert agent._dominant_dims == {}

        # Also excluded when an absent bucket holds 95% of a multi-bucket split.
        agent._record_dominant_dimension(
            "version",
            {
                "buckets": [
                    {"key": absent_key, "count": 19, "pct": 95.0},
                    {"key": "Ver01", "count": 1, "pct": 5.0},
                ],
                "total": 20,
                "group_by": "version",
                "metric": "trace_count",
            },
        )
        assert agent._dominant_dims == {}

    @pytest.mark.parametrize("value", ["none", "null"])
    def test_literal_attribute_values_can_be_dominant(self, project, value):
        cluster, _ = _make_cluster(project, "S-ATTR01")
        agent = _make_agent(cluster, project)
        with patch(
            "ee.agenthub.cluster_rca.agent.aggregate_attribute_over_traces",
            return_value=[AttributeBucket(value=value, count=5)],
        ):
            agent._execute_tool(
                "aggregate",
                {"metric": "trace_count", "filter": {}, "group_by": "attr.tool_choice"},
            )

        assert agent._dominant_dims == {"attr.tool_choice": (value, 100.0)}

    def test_uniformly_absent_fields_do_not_fake_convergence_in_run_loop(self, project):
        """Two uniformly-absent dimensions must not trigger convergence hard-stop."""
        cfg = _make_eval_config(project, name="Completeness")
        cluster, _ = _make_cluster(
            project,
            "E-957AE272",
            source=ClusterSource.EVAL,
            eval_config=cfg,
            issue_group="Completeness",
            trace_count=5,
        )
        agent = _make_agent(cluster, project)

        tool_results: list[dict] = []
        orig_execute = agent._execute_tool

        def _capture_execute(name: str, args: dict) -> dict:
            out = orig_execute(name, args)
            tool_results.append({"name": name, "args": dict(args), "result": out})
            return out

        agent._execute_tool = _capture_execute

        # 2 absent-field aggregates + 3 further turns (past CONVERGENCE_GRACE=3)
        # + final submit_synthesis. Without the fix, turn 2 fakes convergence
        # and turn 5 hard-stops with terminated_reason='converged'.
        replies = [
            _tool_call_reply(
                "aggregate",
                {"metric": "trace_count", "filter": {}, "group_by": "version"},
                "c1",
            ),
            _tool_call_reply(
                "aggregate",
                {"metric": "trace_count", "filter": {}, "group_by": "session_id"},
                "c2",
            ),
            _tool_call_reply(
                "aggregate",
                {"metric": "span_count", "filter": {}, "group_by": "span_status"},
                "c3",
            ),
            _tool_call_reply(
                "aggregate",
                {"metric": "span_count", "filter": {}, "group_by": "span_type"},
                "c4",
            ),
            _tool_call_reply(
                "aggregate",
                {"metric": "span_count", "filter": {}, "group_by": "span_tool_name"},
                "c5",
            ),
            _tool_call_reply(
                "submit_synthesis",
                {
                    "synthesis": (
                        "All five traces fail completeness checks across mixed spans. "
                        "No single version or tool isolates the failure."
                    ),
                    "fix": "Inspect the failing traces and prompt inputs.",
                    "confidence": "L",
                },
                "c6",
            ),
        ]

        def _fake_trace_agg(_pid, _tids, _gb):
            return [{"key": "(none)", "count": 5}], 5

        def _fake_span_agg(_pid, _tids, gb):
            if gb == "span_status":
                return [{"key": "ERROR", "count": 3}, {"key": "OK", "count": 2}], 5
            if gb == "span_type":
                return [{"key": "LLM", "count": 3}, {"key": "TOOL", "count": 2}], 5
            return [{"key": "search", "count": 3}, {"key": "fetch", "count": 2}], 5

        with (
            patch(
                "ee.agenthub.cluster_rca.agent.call_llm_raw",
                side_effect=lambda _client, **kw: replies.pop(0),
            ),
            patch(
                "ee.agenthub.cluster_rca.agent.aggregate_trace_field",
                side_effect=_fake_trace_agg,
            ),
            patch(
                "ee.agenthub.cluster_rca.agent.aggregate_span_field",
                side_effect=_fake_span_agg,
            ),
        ):
            result = agent.run()

        assert result.terminated_reason == "synthesis_submitted"
        assert result.investigation_complete is True
        assert agent._dominant_dims == {}
        assert agent._converged_at_turn is None

        version_res = tool_results[0]["result"]
        session_res = tool_results[1]["result"]
        assert version_res["buckets"] == [
            {"key": "(no version)", "count": 5, "pct": 100.0}
        ]
        assert version_res["degenerate"] is True
        assert version_res["information"] == "none"
        assert "_convergence_signal" not in version_res

        assert session_res["buckets"] == [
            {"key": "(no session)", "count": 5, "pct": 100.0}
        ]
        assert session_res["degenerate"] is True
        assert session_res["information"] == "none"
        assert "_convergence_signal" not in session_res

    def test_real_dominant_dimensions_still_converge(self, project):
        """Two real non-absent dominant dimensions still emit _convergence_signal."""
        cluster, _ = _make_cluster(project, "E-REAL01", source=ClusterSource.EVAL)
        agent = _make_agent(cluster, project)

        with (
            patch(
                "ee.agenthub.cluster_rca.agent.aggregate_span_field",
                return_value=([{"key": "billing-api", "count": 5}], 5),
            ),
            patch(
                "ee.agenthub.cluster_rca.agent.aggregate_attribute_over_traces",
                return_value=[AttributeBucket(value="ap-south", count=5)],
            ),
        ):
            first = agent._execute_tool(
                "aggregate",
                {"metric": "span_count", "filter": {}, "group_by": "span_tool_name"},
            )
            second = agent._execute_tool(
                "aggregate",
                {"metric": "trace_count", "filter": {}, "group_by": "attr.region"},
            )

        assert first["degenerate"] is True
        assert first["information"] == "none"
        assert "_convergence_signal" not in first

        assert second["degenerate"] is True
        assert second["information"] == "none"
        assert agent._dominant_dims == {
            "span_tool_name": ("billing-api", 100.0),
            "attr.region": ("ap-south", 100.0),
        }
        assert "_convergence_signal" in second
        assert "span_tool_name=billing-api" in second["_convergence_signal"]
        assert "attr.region=ap-south" in second["_convergence_signal"]

    def test_real_95_pct_bucket_records_dominance_without_degenerate_flag(
        self, project
    ):
        cluster, _ = _make_cluster(project, "E-MIXED01", source=ClusterSource.EVAL)
        agent = _make_agent(cluster, project)
        ver_uuid = str(uuid.uuid4())

        with patch(
            "ee.agenthub.cluster_rca.agent.aggregate_trace_field",
            return_value=(
                [{"key": ver_uuid, "count": 19}, {"key": "(none)", "count": 1}],
                20,
            ),
        ):
            res = agent._execute_tool(
                "aggregate",
                {"metric": "trace_count", "filter": {}, "group_by": "version"},
            )

        assert "degenerate" not in res
        assert "information" not in res
        assert "version" in agent._dominant_dims
        key, pct = agent._dominant_dims["version"]
        assert key == "Ver01"
        assert pct == 95.0


@pytest.mark.django_db
class TestClusterDefiningGroupByRejection:
    """Only a uniform rollup can be rejected for repeating the cluster value."""

    @pytest.mark.parametrize("metric", ["trace_count", "scan_issue_count"])
    @pytest.mark.parametrize(
        ("group_by", "expected_val"),
        [
            ("scan_issue_category", "Incorrect Problem Identification"),
            ("scan_issue_group", "Tool-related"),
            ("scan_issue_fix_layer", "Tools"),
        ],
    )
    def test_scanner_cluster_rejects_defining_fields(
        self, project, metric, group_by, expected_val
    ):
        cluster, trace_ids = _make_cluster(
            project,
            "S-E3B12146",
            source=ClusterSource.SCANNER,
            issue_category="Incorrect Problem Identification",
            issue_group="Tool-related",
            fix_layer="Tools",
            trace_count=3,
        )
        for tid in trace_ids:
            _add_finding(
                project,
                cluster,
                tid,
                category="Incorrect Problem Identification",
                group_label="Tool-related",
                fix_layer="Tools",
            )
        agent = _make_agent(cluster, project)

        res = agent._execute_tool(
            "aggregate",
            {"metric": metric, "filter": {}, "group_by": group_by},
        )

        assert res["is_error"] is True
        assert res["code"] == ERROR_CODE_INVALID_ARGS
        assert expected_val in res["message"]
        assert group_by in res["message"]
        assert agent._dominant_dims == {}

    @pytest.mark.parametrize("metric", ["trace_count", "scan_issue_count"])
    def test_scanner_seed_fields_preserve_mixed_buckets(self, project, metric):
        cluster, trace_ids = _make_cluster(
            project,
            "S-MIXED01",
            issue_category="Goal Deviation",
            issue_group="Tool-related",
            fix_layer="Tools",
            trace_count=3,
        )
        for tid in trace_ids[:2]:
            _add_finding(project, cluster, tid)
        _add_finding(
            project,
            cluster,
            trace_ids[2],
            category="Timeout",
            group_label="Planning",
            fix_layer="Prompt",
        )
        agent = _make_agent(cluster, project)

        for group_by, expected in (
            ("scan_issue_category", {"Goal Deviation": 2, "Timeout": 1}),
            ("scan_issue_group", {"Tool-related": 2, "Planning": 1}),
            ("scan_issue_fix_layer", {"Tools": 2, "Prompt": 1}),
        ):
            result = agent._execute_tool(
                "aggregate", {"metric": metric, "filter": {}, "group_by": group_by}
            )
            assert result["total"] == 3
            assert {b["key"]: b["count"] for b in result["buckets"]} == expected
            assert "degenerate" not in result

    def test_single_bucket_can_differ_from_the_scanner_seed(self, project):
        cluster, trace_ids = _make_cluster(project, "S-SEED01", fix_layer="Tools")
        for tid in trace_ids:
            _add_finding(project, cluster, tid, fix_layer="Prompt")

        result = _make_agent(cluster, project)._execute_tool(
            "aggregate",
            {"metric": "trace_count", "filter": {}, "group_by": "scan_issue_fix_layer"},
        )

        assert result["buckets"] == [{"key": "Prompt", "count": 5, "pct": 100.0}]
        assert result["degenerate"] is True

    @pytest.mark.parametrize("failure", [RuntimeError, TypeError, ValueError])
    def test_definition_lookup_failure_is_logged_and_cached(self, project, failure):
        cluster, trace_ids = _make_cluster(
            project, "S-CACHE01", issue_category="Goal Deviation"
        )
        for tid in trace_ids:
            _add_finding(project, cluster, tid)
        agent = _make_agent(cluster, project)

        with (
            patch(
                "ee.agenthub.cluster_rca.agent.selectors.get_cluster_for_read",
                side_effect=failure("lookup failed"),
            ) as lookup,
            patch("ee.agenthub.cluster_rca.agent.logger.warning") as warning,
        ):
            for metric in ("trace_count", "scan_issue_count"):
                result = agent._execute_tool(
                    "aggregate",
                    {"metric": metric, "filter": {}, "group_by": "scan_issue_category"},
                )
                assert result["degenerate"] is True
                assert result["total"] == len(trace_ids)

        lookup.assert_called_once_with(str(cluster.id), str(project.id))
        warning.assert_called_once_with(
            "cluster_rca_definition_lookup_failed",
            cluster_uuid=str(cluster.id),
            error_type=failure.__name__,
        )

    def test_scanner_cluster_allows_unset_field_and_preserves_list_rollups(
        self, project
    ):
        """Unset cluster fields stay aggregatable; list() rollups keep working."""
        cluster, trace_ids = _make_cluster(
            project,
            "S-813333B2",
            source=ClusterSource.SCANNER,
            issue_category="Goal Deviation",
            issue_group=None,
            fix_layer=None,
            trace_count=3,
        )
        _add_finding(project, cluster, trace_ids[0], fix_layer="Tools")
        _add_finding(project, cluster, trace_ids[1], fix_layer="Tools")
        _add_finding(project, cluster, trace_ids[2], fix_layer="Prompt")
        agent = _make_agent(cluster, project)

        # Defining field (issue_category) is rejected on aggregate...
        rejected = agent._execute_tool(
            "aggregate",
            {
                "metric": "scan_issue_count",
                "filter": {},
                "group_by": "scan_issue_category",
            },
        )
        assert rejected["is_error"] is True
        assert rejected["code"] == ERROR_CODE_INVALID_ARGS

        # ...while unset field (fix_layer) is allowed on aggregate...
        allowed = agent._execute_tool(
            "aggregate",
            {
                "metric": "scan_issue_count",
                "filter": {},
                "group_by": "scan_issue_fix_layer",
            },
        )
        assert not allowed.get("is_error")
        assert allowed["total"] == 3
        assert "degenerate" not in allowed
        assert {b["key"]: b["count"] for b in allowed["buckets"]} == {
            "Tools": 2,
            "Prompt": 1,
        }

        # ...and internal list() rollup handlers continue working on the cluster.
        cat_list = agent._execute_tool(
            "list", {"dimension": "scan_issue_categories", "filter": {}}
        )
        assert not cat_list.get("is_error")
        assert cat_list["items"] == [
            {"key": "Goal Deviation", "count": 3, "pct": 100.0}
        ]

        layer_list = agent._execute_tool(
            "list", {"dimension": "fix_layers", "filter": {}}
        )
        assert not layer_list.get("is_error")
        assert layer_list["total_count"] == 2

    def test_eval_cluster_rejects_eval_metric_but_allows_scanner_dimensions(
        self, project
    ):
        cfg = _make_eval_config(project, name="Faithfulness")
        cluster, trace_ids = _make_cluster(
            project,
            "E-EF4D735B",
            source=ClusterSource.EVAL,
            eval_config=cfg,
            issue_group="Faithfulness",
            trace_count=4,
        )
        for tid in trace_ids:
            _add_eval(tid, cfg)
        agent = _make_agent(cluster, project)

        rejected = agent._execute_tool(
            "aggregate",
            {"metric": "trace_count", "filter": {}, "group_by": "eval_metric"},
        )
        assert rejected["is_error"] is True
        assert rejected["code"] == ERROR_CODE_INVALID_ARGS
        assert "Faithfulness" in rejected["message"]

        # Scanner dimensions do not define an eval cluster.
        allowed = agent._execute_tool(
            "aggregate",
            {"metric": "trace_count", "filter": {}, "group_by": "scan_issue_category"},
        )
        assert not allowed.get("is_error")
        assert allowed["buckets"] == []

    def test_eval_metric_includes_other_evals_on_member_traces(self, project):
        cfg = _make_eval_config(project, name="Faithfulness")
        other = _make_eval_config(project, name="Completeness")
        cluster, trace_ids = _make_cluster(
            project,
            "E-MIXED02",
            source=ClusterSource.EVAL,
            eval_config=cfg,
            trace_count=3,
        )
        for tid in trace_ids:
            _add_eval(tid, cfg)
        _add_eval(trace_ids[0], other)

        result = _make_agent(cluster, project)._execute_tool(
            "aggregate",
            {"metric": "trace_count", "filter": {}, "group_by": "eval_metric"},
        )

        assert result["total"] == 4
        assert result["buckets"] == [
            {"key": "Faithfulness", "count": 3, "pct": 75.0},
            {"key": "Completeness", "count": 1, "pct": 25.0},
        ]
        assert "degenerate" not in result

    def test_llm_cannot_bypass_defining_guard_with_internal_kwarg(self, project):
        cluster, _ = _make_cluster(
            project,
            "S-22158DC2",
            source=ClusterSource.SCANNER,
            issue_group="Tool-related",
            trace_count=3,
        )
        agent = _make_agent(cluster, project)

        res = agent._execute_tool(
            "aggregate",
            {
                "metric": "trace_count",
                "filter": {},
                "group_by": "scan_issue_group",
                "reject_cluster_defining": False,
            },
        )
        assert res["is_error"] is True
        assert res["code"] == ERROR_CODE_INVALID_ARGS

    @pytest.mark.parametrize(
        "group_by", ["attr.fi.skill.files_read.path", "attr.fi.skill", "attr.fi"]
    )
    def test_file_read_evidence_keys_are_refused(self, project, group_by):
        cluster, _ = _make_cluster(project, "S-FILES01")
        agent = _make_agent(cluster, project)
        with patch(
            "ee.agenthub.cluster_rca.agent.aggregate_attribute_over_traces"
        ) as aggregate:
            res = agent._execute_tool(
                "aggregate",
                {"metric": "trace_count", "filter": {}, "group_by": group_by},
            )

        assert res["is_error"] is True
        assert res["code"] == ERROR_CODE_INVALID_ARGS
        aggregate.assert_not_called()


@pytest.mark.django_db
class TestDegenerateSingleBucketMarker:
    """Single-bucket 100% aggregates carry explicit degenerate/information markers."""

    def test_builtin_and_attr_single_bucket_100_pct_are_marked_degenerate(
        self, project
    ):
        cluster, _ = _make_cluster(
            project, "E-DEGEN01", source=ClusterSource.EVAL, trace_count=4
        )
        agent = _make_agent(cluster, project)

        with (
            patch(
                "ee.agenthub.cluster_rca.agent.aggregate_span_field",
                return_value=([{"key": "ERROR", "count": 4}], 4),
            ),
            patch(
                "ee.agenthub.cluster_rca.agent.aggregate_attribute_over_traces",
                return_value=[AttributeBucket(value="prod", count=4)],
            ),
        ):
            builtin_res = agent._execute_tool(
                "aggregate",
                {"metric": "span_count", "filter": {}, "group_by": "span_status"},
            )
            attr_res = agent._execute_tool(
                "aggregate",
                {"metric": "trace_count", "filter": {}, "group_by": "attr.env"},
            )

        for res in (builtin_res, attr_res):
            assert res["total"] == 4
            assert len(res["buckets"]) == 1
            assert res["buckets"][0]["pct"] == 100.0
            assert res["degenerate"] is True
            assert res["information"] == "none"

    @pytest.mark.parametrize("category", [None, "Timeout"])
    def test_multi_bucket_and_partial_single_bucket_omit_degenerate_marker(
        self, project, category
    ):
        cluster, trace_ids = _make_cluster(
            project,
            "S-PARTIAL1",
            source=ClusterSource.SCANNER,
            issue_category=category,
            issue_group=None,
            fix_layer=None,
            trace_count=5,
        )
        # Only 3 of 5 traces have a finding → single bucket at 60.0% (< 100%).
        for tid in trace_ids[:3]:
            _add_finding(project, cluster, tid, category="Timeout")
        agent = _make_agent(cluster, project)

        partial = agent._execute_tool(
            "aggregate",
            {"metric": "trace_count", "filter": {}, "group_by": "scan_issue_category"},
        )
        assert partial["buckets"] == [{"key": "Timeout", "count": 3, "pct": 60.0}]
        assert "degenerate" not in partial
        assert "information" not in partial

        # Rounding to 100.0% cannot turn partial coverage into uniformity.
        with patch(
            "ee.agenthub.cluster_rca.agent.aggregate_span_field",
            return_value=([{"key": "ERROR", "count": 9999}], 10000),
        ):
            rounded = agent._execute_tool(
                "aggregate",
                {"metric": "span_count", "filter": {}, "group_by": "span_status"},
            )
        assert rounded["buckets"][0]["pct"] == 100.0
        assert "degenerate" not in rounded
        assert "information" not in rounded

        # Two non-zero buckets even when top rounds to 100.0% (9999/10000).
        with patch(
            "ee.agenthub.cluster_rca.agent.aggregate_span_field",
            return_value=(
                [{"key": "tool_a", "count": 9999}, {"key": "tool_b", "count": 1}],
                10000,
            ),
        ):
            multi = agent._execute_tool(
                "aggregate",
                {"metric": "span_count", "filter": {}, "group_by": "span_tool_name"},
            )
        assert len(multi["buckets"]) == 2
        assert multi["buckets"][0]["pct"] == 100.0
        assert "degenerate" not in multi
        assert "information" not in multi


class TestFailedReadsAreNotEmptyResults:
    """A read ClickHouse refuses reaches the agent as an error, never as "this
    cluster has none", which it is told to accept as a settled fact."""

    @pytest.fixture
    def refusing_clickhouse(self):
        with (
            patch(
                "tracer.services.clickhouse.cluster_rca_spans._analytics."
                "execute_ch_query",
                side_effect=RuntimeError("Max query size exceeded"),
            ) as execute,
            pinned_read_state(TrajectoryReadState.NOT_READY),
        ):
            yield execute

    @pytest.mark.parametrize(
        ("tool", "args"),
        [
            ("list", {"dimension": "spans"}),
            ("list", {"dimension": "traces"}),
            ("list", {"dimension": "sessions"}),
            ("list", {"dimension": "error_messages"}),
            ("list", {"dimension": "tool_names"}),
            ("aggregate", {"metric": "span_count", "group_by": "span_status"}),
            ("aggregate", {"metric": "trace_count", "group_by": "session_id"}),
            ("timeline", {"bucket": "hour"}),
        ],
    )
    def test_a_refused_read_is_a_retryable_tool_error(
        self, project, refusing_clickhouse, tool, args
    ):
        cluster, _ = _make_cluster(project, "S-REFUSED1")
        agent = _make_agent(cluster, project)

        first = agent._execute_tool(tool, dict(args))
        again = agent._execute_tool(tool, dict(args))

        assert first["code"] == ERROR_CODE_UNAVAILABLE
        assert "Max query size" not in first["message"]
        # A failed call is not remembered as one that succeeded.
        assert again["code"] == ERROR_CODE_UNAVAILABLE

    @pytest.mark.parametrize("source", [ClusterSource.SCANNER, ClusterSource.EVAL])
    def test_the_manifest_does_not_report_an_unknown_span_count_as_zero(
        self, project, refusing_clickhouse, source
    ):
        cluster, trace_ids = _make_cluster(project, "S-MANIFEST", source=source)
        agent = _make_agent(cluster, project)

        payload = agent._execute_tool(
            "read", {"entity": "cluster", "id": cluster.cluster_id}
        )

        assert payload["telemetry"]["traces"] == len(trace_ids)
        assert payload["telemetry"]["spans"] is None
        note = payload.get("telemetry_note", "")
        assert "NO span-level" not in note
        assert "No span-level" not in note
