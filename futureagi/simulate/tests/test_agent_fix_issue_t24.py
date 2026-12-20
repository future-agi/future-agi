"""Slice 3 tests: Error Feed issue plan linking/diagnosis/fit warnings (T24 #1/#3),
diagnosis_override flow (T24 #5), run_version_labels git metadata (X2), and
launch-options must_pass_summary (X4)."""

from __future__ import annotations

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from simulate.models import (
    AgentDefinition,
    HarnessAgentVersionRuntime,
    HarnessSuiteMember,
    HostedHarnessJob,
)
from simulate.pydantic_schemas.agent_fix import FixRequest
from simulate.pydantic_schemas.agent_fix_issue import IssueLaunch
from simulate.selectors.agent_fix import engine_brief
from simulate.selectors.agent_fix_issue import default_environment
from simulate.services.agent_fix_issue import advance_issue_job
from simulate.services.harness_versioning.read import run_version_labels
from simulate.tests.test_agent_fix_api import BASE as RUNS
from simulate.tests.test_agent_fix_api import browser_client as browser_client
from simulate.tests.test_agent_fix_api import entitled as entitled
from simulate.tests.test_agent_fix_issue import (
    ISSUES,
    _import,
    _in_review,
    _kept,
    _members,
    _roots,
    _sdk,
)
from simulate.tests.test_agent_fix_issue import boundaries as boundaries
from simulate.tests.test_agent_fix_issue import issue as issue
from simulate.tests.test_agent_fix_issue import issues_entitled as issues_entitled
from simulate.tests.test_agent_fix_issue import project as project
from simulate.tests.test_agent_fix_services import (
    _receipts,
)
from simulate.tests.test_agent_fix_services import (
    any_suite_may_launch as any_suite_may_launch,
)
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - fixtures
    environment as environment,
)
from simulate.tests.test_agent_fix_services import source_run as source_run
from simulate.tests.test_agent_fix_services import temporal as temporal
from simulate.tests.test_agent_fix_services import versioning_on as versioning_on
from simulate.tests.test_harness_agent_versions import _environment
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from simulate.tests.test_harness_versioning_runs import _versioned
from tracer.models.trace_error_analysis import ErrorClusterTraces
from tracer.models.trace_grouping import TraceGroupingIssueState, TraceGroupingScope
from tracer.models.trace_investigation import TraceInvestigationGroupingStatus
from tracer.tests.test_grouping_snapshot import _saved_report

pytestmark = pytest.mark.django_db


def _grouping_state(issue, mechanism: dict) -> TraceGroupingIssueState:
    scope, _ = TraceGroupingScope.objects.get_or_create(
        project=issue.project,
        defaults={
            "organization_id": issue.project.organization_id,
            "workspace_id": issue.project.workspace_id,
        },
    )
    return TraceGroupingIssueState.objects.create(
        scope=scope,
        cluster=issue,
        mechanism=mechanism,
    )


class TestDefaultEnvironmentResolution:
    def test_prefers_production_project_linked_agent_before_prior_import(
        self, environment, project, issue, user, workspace, storage
    ):
        from simulate.tests.test_harness_affected_scenarios import _proved_on

        other_env = _environment(user, workspace, "other-prior-env", storage)
        _proved_on(other_env, other_env.environment_version)
        # Prior EvidenceImport points to other_env
        _import(other_env, issue, ["t-old"], project=project)

        # Link environment's agent to project via production_project
        agent = environment.run_test.agent_definition
        AgentDefinition.no_workspace_objects.filter(id=agent.id).update(
            production_project=project
        )

        envs = HostedHarnessJob.no_workspace_objects.filter(
            id__in=[environment.id, other_env.id]
        )
        assert default_environment(project, envs).id == environment.id

        # Without a linked agent, falls back to prior EvidenceImport
        AgentDefinition.no_workspace_objects.filter(id=agent.id).update(
            production_project=None
        )
        assert default_environment(project, envs).id == other_env.id


class TestIssuePlanMetadataAndWarnings:
    def test_plan_returns_linked_agent_editable_flag_diagnosis_and_modality_warning(
        self, auth_client, project, issue, user, workspace, storage
    ):
        from simulate.tests.test_harness_affected_scenarios import _proved_on

        # Hosted Vapi environment linked to project -> agent_editable=False
        vapi_env = _versioned(user, workspace, "vapi-plan-env", storage)
        _proved_on(vapi_env, vapi_env.environment_version)
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=vapi_env.agent_version_id
        ).update(
            source_kind=HarnessAgentVersionRuntime.SourceKind.PROVIDER,
            source={"provider": "vapi", "assistant_id": "asst_123"},
        )
        # Mark environment as chat while issue traces are voice calls ("call")
        HostedHarnessJob.no_workspace_objects.filter(id=vapi_env.id).update(
            payload={
                **(vapi_env.payload or {}),
                "agent": {
                    **((vapi_env.payload or {}).get("agent") or {}),
                    "connector": "http_chat",
                },
            }
        )
        agent = vapi_env.run_test.agent_definition
        AgentDefinition.no_workspace_objects.filter(id=agent.id).update(
            production_project=project
        )

        issue.combined_description = "Agent quotes double refund."
        issue.save(update_fields=["combined_description"])
        _grouping_state(
            issue,
            {
                "mechanism": "Sums line items twice.",
                "fix_hypothesis": "Call refund_order() once after summing items.",
                "falsifier": "Single-item refunds still double-count.",
            },
        )
        # Canonical Omega report + finding membership so current_memberships() includes the trace
        report = _saved_report(project)
        report.grouping_status = TraceInvestigationGroupingStatus.COMPLETED
        report.save(update_fields=["grouping_status", "updated_at"])
        finding = report.findings.get(finding_id="finding-1")
        finding.cluster = issue
        finding.save(update_fields=["cluster", "updated_at"])
        ErrorClusterTraces.objects.create(
            cluster=issue, trace_id=report.trace_id, finding=finding
        )
        call_roots = {str(report.trace_id): ("conversation", None)}

        with _roots(call_roots):
            res = auth_client.get(
                f"{ISSUES}/plan/",
                {"cluster_id": issue.cluster_id, "project_id": str(project.id)},
            )

        assert res.status_code == 200, res.content
        body = res.json()
        assert body["environment"]["id"] == str(vapi_env.id)
        assert body["project_linked"] is True
        assert body["linked_agent"] == {
            "id": str(agent.id),
            "name": agent.agent_name,
            "source_kind": "provider",
            "editable": False,
        }
        assert body["agent_editable"] is False
        assert body["diagnosis"] == {
            "description": "Agent quotes double refund.",
            "fix_hypothesis": "Call refund_order() once after summing items.",
            "falsifier": "Single-item refunds still double-count.",
        }
        warning_codes = [w["code"] for w in body["fit_warnings"]]
        assert "modality_mismatch" in warning_codes

    @pytest.mark.parametrize(
        ("fields", "shown"),
        [
            (
                {"rca_fix": "  Re-read the booking before quoting.  "},
                "Re-read the booking before quoting.",
            ),
            ({}, None),
            ({"rca_fix": "   "}, None),
            # An issue of sessions is left as it was.
            ({"rca_fix": "Re-read it.", "eval_target_type": "session"}, None),
        ],
    )
    def test_plan_carries_the_root_cause_fix_but_never_its_synthesis(
        self, auth_client, environment, issue, fields, shown
    ):
        synthesis = "Root cause: the agent reuses a stale booking quote."
        for name, value in {"rca_synthesis": synthesis, **fields}.items():
            setattr(issue, name, value)
        issue.save()
        traces = _members(issue, 3)

        with _roots(_sdk(traces)):
            res = auth_client.get(
                f"{ISSUES}/plan/",
                {"cluster_id": issue.cluster_id, "project_id": str(issue.project_id)},
            )

        assert res.status_code == 200, res.content
        assert res.json()["rca_fix"] == shown
        assert synthesis not in res.content.decode()


class TestDiagnosisOverrideFlow:
    def test_diagnosis_override_flows_from_create_and_run_into_fix_request(
        self, auth_client, environment, issue, user, boundaries
    ):
        from simulate.models import AgentFixIssueJob

        traces = _members(issue, 2)
        create_override = "Diagnosis captured at issue plan step."
        with _roots(_sdk(traces)):
            created = auth_client.post(
                f"{ISSUES}/",
                {
                    "cluster_id": issue.cluster_id,
                    "project_id": str(issue.project_id),
                    "environment_id": str(environment.id),
                    "member_ids": traces,
                    "diagnosis_override": create_override,
                },
                format="json",
            )
        assert created.status_code == 201, created.content
        assert created.json()["diagnosis_override"] == create_override
        created_job = AgentFixIssueJob.no_workspace_objects.get(id=created.json()["id"])
        assert created_job.launch == {"diagnosis_override": create_override}

        # Explicitly sending blank diagnosis_override on /run/ clears Step-1 override
        clear_job, _ = _in_review(environment, issue, user, drafts=1)
        clear_job.launch = {"diagnosis_override": "Step 1 hint"}
        clear_job.save(update_fields=["launch"])
        clear_res = auth_client.post(
            f"{ISSUES}/{clear_job.id}/run/",
            {
                "case_ids": _kept(clear_job),
                "surfaces": ["prompt"],
                "budget_credits": 500,
                "max_minutes": 30,
                "diagnosis_override": "",
            },
            format="json",
        )
        assert clear_res.status_code == 202, clear_res.content
        assert clear_res.json()["diagnosis_override"] is None
        clear_job.refresh_from_db()
        assert IssueLaunch.model_validate(clear_job.launch).diagnosis_override is None
        # Release measuring job so the second run below can start cleanly
        clear_job.ending = {"code": "stopped", "message": "Stopped"}
        clear_job.save(update_fields=["ending"])

        # Direct override through /run/ -> advance_issue_job -> FixRequest
        override_text = "Check currency conversion before invoking refund_order."
        job, _case = _in_review(environment, issue, user, drafts=1)
        run_res = auth_client.post(
            f"{ISSUES}/{job.id}/run/",
            {
                "case_ids": _kept(job),
                "surfaces": ["prompt"],
                "budget_credits": 500,
                "max_minutes": 30,
                "diagnosis_override": override_text,
            },
            format="json",
        )
        assert run_res.status_code == 202, run_res.content
        job.refresh_from_db()
        assert (
            IssueLaunch.model_validate(job.launch).diagnosis_override == override_text
        )

        # Complete baseline run with a failing scenario so advance_issue_job launches Epoch
        baseline = job.baseline_run
        assert baseline is not None
        HostedHarnessJob.no_workspace_objects.filter(id=baseline.id).update(
            state=HostedHarnessJob.State.COMPLETED
        )
        baseline.refresh_from_db()
        baseline_keys = [
            ex.source_scenario.scenario_key
            for ex in baseline.scenario_executions.select_related("source_scenario")
        ]
        _receipts(baseline, {key: {"refunded": False} for key in baseline_keys})

        assert advance_issue_job(str(job.id)) is True
        job.refresh_from_db()
        assert job.fix_run is not None
        req = FixRequest.model_validate(job.fix_run.request)
        assert req.diagnosis_override == override_text

    def test_root_cause_synthesis_reaches_the_epoch_brief(
        self, auth_client, environment, issue, user, boundaries
    ):
        issue.rca_synthesis = "  The agent reuses a stale booking quote.  "
        issue.save(update_fields=["rca_synthesis"])
        job, _case = _in_review(environment, issue, user, drafts=1)
        run_res = auth_client.post(
            f"{ISSUES}/{job.id}/run/",
            {
                "case_ids": _kept(job),
                "surfaces": ["prompt"],
                "budget_credits": 500,
                "max_minutes": 30,
            },
            format="json",
        )
        assert run_res.status_code == 202, run_res.content
        job.refresh_from_db()
        baseline = job.baseline_run
        assert baseline is not None
        HostedHarnessJob.no_workspace_objects.filter(id=baseline.id).update(
            state=HostedHarnessJob.State.COMPLETED
        )
        baseline.refresh_from_db()
        baseline_keys = [
            ex.source_scenario.scenario_key
            for ex in baseline.scenario_executions.select_related("source_scenario")
        ]
        _receipts(baseline, {key: {"refunded": False} for key in baseline_keys})

        assert advance_issue_job(str(job.id)) is True
        job.refresh_from_db()
        assert job.fix_run is not None
        stored = FixRequest.model_validate(job.fix_run.request)
        assert stored.rca_synthesis == "The agent reuses a stale booking quote."
        request = engine_brief(job.fix_run).request
        assert request.rca_synthesis == "The agent reuses a stale booking quote."
        # Carried beside the diagnosis: no override is made from it.
        assert request.diagnosis_override is None

    def test_proposer_model_reaches_the_epoch_from_an_issue(
        self, auth_client, environment, issue, user, boundaries, settings
    ):
        settings.AGENT_FIX_ENGINE_MODELS = [
            "deepseek/deepseek-v4.1-flash",
            "openai/gpt-6.1-sol",
        ]
        job, _case = _in_review(environment, issue, user, drafts=1)
        refused = auth_client.post(
            f"{ISSUES}/{job.id}/run/",
            {
                "case_ids": _kept(job),
                "surfaces": ["prompt"],
                "budget_credits": 500,
                "max_minutes": 30,
                "proposer_model": "unlisted/rogue-model",
            },
            format="json",
        )
        assert refused.status_code == 400, refused.content
        assert "openai/gpt-6.1-sol" in str(refused.content)

        run_res = auth_client.post(
            f"{ISSUES}/{job.id}/run/",
            {
                "case_ids": _kept(job),
                "surfaces": ["prompt"],
                "budget_credits": 500,
                "max_minutes": 30,
                "proposer_model": "openai/gpt-6.1-sol",
            },
            format="json",
        )
        assert run_res.status_code == 202, run_res.content
        job.refresh_from_db()
        assert IssueLaunch.model_validate(job.launch).proposer_model == (
            "openai/gpt-6.1-sol"
        )
        baseline = job.baseline_run
        assert baseline is not None
        HostedHarnessJob.no_workspace_objects.filter(id=baseline.id).update(
            state=HostedHarnessJob.State.COMPLETED
        )
        baseline.refresh_from_db()
        baseline_keys = [
            ex.source_scenario.scenario_key
            for ex in baseline.scenario_executions.select_related("source_scenario")
        ]
        _receipts(baseline, {key: {"refunded": False} for key in baseline_keys})

        assert advance_issue_job(str(job.id)) is True
        job.refresh_from_db()
        assert job.fix_run is not None
        stored = FixRequest.model_validate(job.fix_run.request)
        assert stored.proposer_model == "openai/gpt-6.1-sol"
        assert engine_brief(job.fix_run).request.proposer_model == "openai/gpt-6.1-sol"


class TestRunVersionLabelsAndMustPassSummary:
    def test_run_version_labels_populates_git_ref_and_commit_sha_in_one_query(
        self, environment, source_run
    ):
        commit = "deadbeef" * 5
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=source_run.agent_version_id
        ).update(
            source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
            source={
                "repository": "acme/support-agent",
                "ref": "refs/heads/main",
                "commit_sha": commit,
            },
        )
        with CaptureQueriesContext(connection) as captured:
            labels = run_version_labels([source_run.test_execution_id])

        assert len(captured.captured_queries) == 1
        agent_pin = labels[str(source_run.test_execution_id)]["agent_version"]
        assert agent_pin["id"] == str(source_run.agent_version_id)
        assert agent_pin["git_ref"] == "main"
        assert agent_pin["commit_sha"] == commit

    def test_launch_options_returns_must_pass_summary(
        self, browser_client, auth_client, environment, source_run
    ):
        # Mark BOTH suite scenarios explicitly must_pass=True while only KEYS[1] passed
        for member in HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=source_run.suite_version_id
        ):
            member.content = {**(member.content or {}), "must_pass": True}
            member.save(update_fields=["content"])

        res = browser_client.get(
            f"{RUNS}/launch-options/",
            {"source_run_id": str(source_run.test_execution_id)},
        )
        assert res.status_code == 200, res.content
        body = res.json()
        assert body["must_pass_summary"] == {
            "total": 2,
            "rerun_with_candidate": 1,
        }

        # Non-browser callers receive null so hidden-case counts are never leaked
        non_browser = auth_client.get(
            f"{RUNS}/launch-options/",
            {"source_run_id": str(source_run.test_execution_id)},
        )
        assert non_browser.status_code == 200, non_browser.content
        assert non_browser.json()["must_pass_summary"] is None
