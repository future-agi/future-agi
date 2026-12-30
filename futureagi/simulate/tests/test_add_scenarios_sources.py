"""Tests for Add scenarios remaining sources (production traces,
Error Feed issues, failing cases), workspace allow_production_scenarios toggle,
private reproduce runs, reversible reject/unreject, provenance, and X3 keywords."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.test import override_settings

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from simulate.models import (
    AgentDefinition,
    AgentFixRun,
    AgentVersion,
    CallExecution,
    CallTranscript,
    EvidenceImport,
    EvidenceImportCase,
    EvidenceReproduceRun,
    HarnessEnvironmentVersion,
    HarnessSuiteVersion,
    HostedHarnessAttempt,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    RunTest,
    Scenarios,
    TestExecution,
)
from simulate.models.harness_versioning import (
    HashKind,
    VersionOrigin,
    VersionStatus,
)
from simulate.selectors.error_feed_evidence import (
    error_feed_issues,
    imported_observe_sources,
    issue_situations,
)
from simulate.selectors.evidence_import import (
    is_production,
    is_simulated,
    scenario_provenance,
)
from simulate.selectors.evidence_review import import_review
from simulate.selectors.failing_case_evidence import (
    enrich_reliability_rows,
    failing_case_source_id,
)
from simulate.selectors.run_resume import _resumable_jobs
from simulate.selectors.runs import user_environment_runs
from simulate.services.agent_overview import observe_project
from simulate.services.evidence_import import (
    ErrorFeedPick,
    _with_cases,
    create_error_feed_import,
    create_failing_case_import,
    reject_cases,
    require_production_scenarios_allowed,
    unreject_cases,
)
from simulate.services.evidence_reproduce import (
    _chunk_size,
    _launch_reproduce_chunks,
    advance_reproduce,
)
from simulate.services.harness_versioning import archives
from simulate.services.harness_versioning.read import list_versions
from simulate.services.hosted_harness import HostedHarnessError, require_active_pick
from simulate.services.production_project import link_production_project
from tracer.models.project import Project
from tracer.models.trace_error_analysis import ErrorClusterTraces, TraceErrorGroup
from tracer.models.trace_grouping import TraceGroupingIssueState, TraceGroupingScope
from tracer.models.trace_investigation import (
    TraceInvestigationAttempt,
    TraceInvestigationAttemptStatus,
    TraceInvestigationFinding,
    TraceInvestigationGroupingStatus,
    TraceInvestigationJob,
    TraceInvestigationJobState,
    TraceInvestigationReport,
    TraceInvestigationSource,
)
from tracer.selectors.observe_evidence import _call_turns, observe_evidence
from tracer.services.trajectdb.span_reader import TrajectDbSpan as CHSpan


def _make_job(
    *,
    organization: Organization,
    workspace: Workspace,
    run_test: RunTest,
    idempotency_key: str,
    payload: dict | None = None,
    **extra,
) -> HostedHarnessJob:
    return HostedHarnessJob.objects.create(
        organization=organization,
        workspace=workspace,
        run_test=run_test,
        run_id=uuid.uuid4(),
        idempotency_key=idempotency_key,
        request_digest="sha256:" + "0" * 64,
        schema_version="futureagi.harness-job.v1",
        payload=payload if payload is not None else {},
        state=extra.pop("state", HostedHarnessJob.State.COMPLETED),
        seed=42,
        scenario_count=1,
        artifact_level="full",
        max_artifact_bytes=1024,
        deadline_at=datetime.now(UTC) + timedelta(hours=1),
        **extra,
    )


def _make_span(
    *,
    trace_id: str,
    span_id: str = "span-1",
    parent_id: str = "",
    observation_type: str = "chain",
    input_val: str = "",
    output_val: str = "",
    attrs_string: dict | None = None,
    session_id: str = "",
) -> CHSpan:
    now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    return CHSpan(
        id=span_id,
        project_id=str(uuid.uuid4()),
        trace_id=trace_id,
        parent_span_id=parent_id,
        name="span",
        observation_type=observation_type,
        operation_name="",
        start_time=now,
        end_time=now,
        latency_ms=10,
        model="",
        provider="",
        prompt_tokens=0,
        completion_tokens=0,
        total_tokens=0,
        cost=None,
        status="OK",
        status_message="",
        org_id=None,
        project_version_id=None,
        end_user_id=None,
        trace_session_id=session_id or None,
        prompt_version_id=None,
        prompt_label_id=None,
        custom_eval_config_id=None,
        input=input_val,
        output=output_val,
        tags="",
        span_events="",
        metadata="",
        resource_attrs="",
        attributes_extra="",
        attrs_string=attrs_string or {},
        attrs_number={},
        attrs_bool={},
    )


@pytest.mark.parametrize(
    ("attrs", "expected"),
    [
        ({"provider_transcript": "[null]"}, []),
        (
            {
                "provider_transcript": json.dumps(
                    [
                        None,
                        {"role": "user", "content": "Hello"},
                        "note",
                        7,
                        {"role": "assistant", "content": "Welcome"},
                    ]
                )
            },
            [("user", "Hello"), ("agent", "Welcome")],
        ),
        (
            {
                "raw_log": json.dumps(
                    {
                        "messages": [
                            None,
                            {"role": "user", "message": "Hello"},
                            "note",
                            7,
                            {"role": "bot", "message": "Welcome"},
                        ]
                    }
                )
            },
            [("user", "Hello"), ("agent", "Welcome")],
        ),
    ],
    ids=["provider-null", "provider-mixed", "raw-log-mixed"],
)
def test_call_turns_skips_non_object_transcript_entries(attrs, expected):
    root = _make_span(
        trace_id="trace-1", observation_type="conversation", attrs_string=attrs
    )
    turns, _ = _call_turns([root])
    assert [(turn.role, turn.text) for turn in turns] == expected


@pytest.mark.django_db
class TestObserveEvidenceTraceFixes:
    def test_trace_read_keeps_conversation_root_and_parses_call_turns(self):
        org = Organization.objects.create(name="OrgTrace1")
        project = Project.objects.create(
            name="VoiceObserve",
            organization=org,
            trace_type="observe",
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        )
        tid = str(uuid.uuid4())
        conv_root = _make_span(
            trace_id=tid,
            observation_type="conversation",
            attrs_string={
                "provider_transcript": json.dumps(
                    [
                        {"role": "user", "content": "I need a refund"},
                        {"role": "assistant", "content": "Let me check that."},
                    ]
                )
            },
        )
        reader = MagicMock()
        reader.__enter__.return_value = reader
        reader.roots_by_trace_ids.return_value = [conv_root]
        reader.activity_by_trace_ids.return_value = []
        reader.trace_ids_for_span_ids.return_value = {}

        with (
            patch(
                "tracer.services.trajectdb.span_reader.get_reader",
                return_value=reader,
            ),
            patch(
                "tracer.selectors.observe_evidence.retained_spans",
                side_effect=lambda _pid, spans: spans,
            ),
        ):
            result = observe_evidence(project, "trace", [tid])

        assert tid in result
        assert len(result[tid].turns) == 2
        assert result[tid].turns[0].role == "user"
        assert "refund" in result[tid].turns[0].text

    def test_trace_read_falls_back_to_child_llm_spans_when_root_io_empty(self):
        org = Organization.objects.create(name="OrgTrace2")
        project = Project.objects.create(
            name="SdkObserve",
            organization=org,
            trace_type="observe",
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        )
        tid = str(uuid.uuid4())
        wrapper_root = _make_span(
            trace_id=tid,
            span_id="root-1",
            parent_id="",
            observation_type="chain",
            input_val="",
            output_val="",
        )
        child_llm = _make_span(
            trace_id=tid,
            span_id="llm-1",
            parent_id="root-1",
            observation_type="llm",
            input_val="Where is my order 42?",
            output_val="Order 42 ships tomorrow.",
        )
        reader = MagicMock()
        reader.__enter__.return_value = reader
        reader.roots_by_trace_ids.return_value = [wrapper_root]
        reader.list_by_trace_ids.return_value = [wrapper_root, child_llm]
        reader.activity_by_trace_ids.return_value = []
        reader.trace_ids_for_span_ids.return_value = {}

        with (
            patch(
                "tracer.services.trajectdb.span_reader.get_reader",
                return_value=reader,
            ),
            patch(
                "tracer.selectors.observe_evidence.retained_spans",
                side_effect=lambda _pid, spans: spans,
            ),
        ):
            result = observe_evidence(project, "trace", [tid])

        assert tid in result
        assert [t.text for t in result[tid].turns] == [
            "Where is my order 42?",
            "Order 42 ships tomorrow.",
        ]


@pytest.mark.django_db
class TestProductionProjectAndWorkspaceGuard:
    def _fixtures(self):
        user = User.objects.create(
            email=f"u-{uuid.uuid4().hex[:8]}@example.com", name="Owner"
        )
        org = Organization.objects.create(name=f"Org-{uuid.uuid4().hex[:6]}")
        ws = Workspace.objects.create(
            name=f"ws-{uuid.uuid4().hex[:6]}",
            organization=org,
            created_by=user,
            is_default=True,
        )
        project = Project.objects.create(
            name="ProdObserve",
            organization=org,
            workspace=ws,
            trace_type="observe",
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        )
        agent = AgentDefinition.objects.create(
            agent_name="EndpointAgent",
            organization=org,
            workspace=ws,
            inbound=True,
        )
        run_test = RunTest.objects.create(
            name="EnvTest",
            organization=org,
            workspace=ws,
            agent_definition=agent,
        )
        env = _make_job(
            organization=org,
            workspace=ws,
            run_test=run_test,
            idempotency_key=f"env-{uuid.uuid4().hex}",
            payload={
                "source": {"kind": "github", "ref": "main", "commit_sha": "abcdef1234"}
            },
        )
        return user, org, ws, project, agent, run_test, env

    def test_endpoint_and_unsetup_agents_can_link_production_project(self):
        _user, _org, ws, project, agent, _rt, _env = self._fixtures()
        linked = link_production_project(
            agent_definition=agent, project_id=project.id, workspace=ws
        )
        assert linked is not None and linked.id == project.id
        assert observe_project(agent, "endpoint") == {
            "id": str(project.id),
            "name": project.name,
        }
        assert observe_project(agent, None) == {
            "id": str(project.id),
            "name": project.name,
        }

    def test_workspace_allow_production_scenarios_enforces_403_for_prod_only(self):
        _user, _org, ws, project, _agent, _rt, env = self._fixtures()
        ws.allow_production_scenarios = False
        ws.save(update_fields=["allow_production_scenarios"])
        env.refresh_from_db()

        for kind in ("session", "call", "trace", "error_feed"):
            with pytest.raises(HostedHarnessError) as exc_info:
                require_production_scenarios_allowed(
                    env, source_kind=kind, project=project
                )
            assert exc_info.value.status_code == 403
            assert exc_info.value.code == "production_scenarios_disabled"

        with pytest.raises(HostedHarnessError) as exc_info:
            require_production_scenarios_allowed(
                env, source_kind="dataset", declared_production=True
            )
        assert exc_info.value.status_code == 403

        # Failing cases and non-production datasets/transcripts remain allowed.
        require_production_scenarios_allowed(env, source_kind="failing_case")
        require_production_scenarios_allowed(
            env, source_kind="dataset", declared_production=False
        )
        require_production_scenarios_allowed(
            env, source_kind="transcript", declared_production=False
        )


@pytest.mark.django_db
class TestErrorFeedFailingCasesAndReproduce:
    def _setup_env(self):
        user = User.objects.create(
            email=f"dev-{uuid.uuid4().hex[:8]}@example.com", name="Dev"
        )
        org = Organization.objects.create(name=f"OrgEF-{uuid.uuid4().hex[:6]}")
        ws = Workspace.objects.create(
            name=f"ws-ef-{uuid.uuid4().hex[:6]}",
            organization=org,
            created_by=user,
            is_default=True,
        )
        project = Project.objects.create(
            name="AgentProd",
            organization=org,
            workspace=ws,
            trace_type="observe",
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        )
        agent = AgentDefinition.objects.create(
            agent_name="SupportAgent",
            organization=org,
            workspace=ws,
            inbound=True,
            production_project=project,
        )
        run_test = RunTest.objects.create(
            name="SupportEnv",
            organization=org,
            workspace=ws,
            agent_definition=agent,
        )
        env = _make_job(
            organization=org,
            workspace=ws,
            run_test=run_test,
            idempotency_key=f"env-{uuid.uuid4().hex}",
            payload={
                "source": {"kind": "github", "ref": "main", "commit_sha": "1234567890"},
                "runtime": {"max_duration_seconds": 600},
                "retry": {
                    "max_infrastructure_attempts": 2,
                    "initial_backoff_seconds": 5,
                    "max_backoff_seconds": 30,
                },
                "metadata": {},
            },
        )
        return user, org, ws, project, agent, run_test, env

    def test_error_feed_situations_uses_prototypes_and_creates_mixed_import(self):
        user, org, ws, project, _agent, _rt, env = self._setup_env()
        issue = TraceErrorGroup.objects.create(
            project=project,
            cluster_id="ISS-1042",
            error_type="PolicyViolation",
            issue_group="Policy",
            title="Agent refunds without checking order status",
            combined_description="Repeated premature refunds",
            target_type="error_feed",
            priority="high",
            status="for_review",
            error_count=12,
            unique_traces=8,
        )
        TraceErrorGroup.objects.create(
            project=project,
            cluster_id="ISS-1043",
            error_type="PolicyViolation",
            issue_group="Policy",
            title="Resolved old issue",
            combined_description="Already fixed",
            target_type="error_feed",
            priority="low",
            status="resolved",
            error_count=3,
            unique_traces=2,
        )
        now = datetime.now(UTC)
        trace_id = str(uuid.uuid4())
        inv_job = TraceInvestigationJob.no_workspace_objects.create(
            organization=org,
            workspace=ws,
            project=project,
            trace_id=trace_id,
            root_span_id="0123456789abcdef",
            root_end_time=now,
            generation=1,
            state=TraceInvestigationJobState.COMPLETED,
            not_before=now,
        )
        inv_attempt = TraceInvestigationAttempt.no_workspace_objects.create(
            job=inv_job,
            generation=1,
            worker_id="test-worker",
            engine_version="omega-v1",
            status=TraceInvestigationAttemptStatus.COMPLETED,
            lease_token_digest="d" * 64,
            lease_expires_at=now + timedelta(minutes=5),
            read_cutoff=now,
            memory_snapshot_id="mem-1",
            memory_digest=f"sha256:{'a' * 64}",
            memory=[],
            limits={},
            completed_at=now,
        )
        report = TraceInvestigationReport.no_workspace_objects.create(
            organization=org,
            workspace=ws,
            project=project,
            trace_id=trace_id,
            source=TraceInvestigationSource.OMEGA,
            recorded_at=now,
            is_current=True,
            has_issues=True,
            job=inv_job,
            attempt=inv_attempt,
            idempotency_key=f"test-ef-{uuid.uuid4().hex}",
            result_digest=f"sha256:{'b' * 64}",
            contract_version="omega-investigation/v1",
            evidence_digest=f"sha256:{'c' * 64}",
            execution_status="completed",
            outcome="failure",
            coverage_scope="available trace",
            observed_span_count=2,
            read_complete=True,
            future_arrivals_known=False,
            model_calls=1,
            input_tokens=100,
            output_tokens=20,
            cost_usd=Decimal("0.001"),
            cost_status="complete",
            grouping_status=TraceInvestigationGroupingStatus.COMPLETED,
        )
        finding = TraceInvestigationFinding.objects.create(
            id=uuid.uuid4(),
            report=report,
            finding_id="f-1",
            ordinal=1,
            statement="Issued refund before verifying delivery status",
            cluster=issue,
        )
        ErrorClusterTraces.objects.create(
            cluster=issue,
            trace_id=trace_id,
            finding_id=finding.id,
        )
        scope = TraceGroupingScope.objects.create(
            project=project, organization=org, workspace=ws
        )
        TraceGroupingIssueState.objects.create(
            scope=scope,
            cluster=issue,
            prototype_occurrence_ids=[str(finding.id)],
        )

        # Open issue list returns non-resolved feed issues with counts & metadata.
        listed = error_feed_issues(env, project=project, status="open")
        assert listed["total"] == 1
        assert [row["cluster_id"] for row in listed["items"]] == ["ISS-1042"]
        assert listed["items"][0]["title"] == issue.title
        assert listed["items"][0]["description"] == issue.combined_description
        assert listed["items"][0]["error_count"] == 12
        assert listed["items"][0]["unique_traces"] == 8
        assert listed["items"][0]["situations_count"] == 1
        assert error_feed_issues(env, project=project, status="all")["total"] == 2

        with patch(
            "simulate.selectors.error_feed_evidence.member_units",
            return_value={trace_id: ("trace", trace_id, "2026-12-01T10:00:00Z")},
        ):
            expanded = issue_situations(env, project, "ISS-1042")

        assert expanded is not None
        assert len(expanded["situations"]) == 1
        assert expanded["situations"][0]["summary"] == finding.statement
        assert expanded["situations"][0]["unit"] == "trace"
        assert expanded["situations"][0]["already_added"] is False

        with patch(
            "simulate.services.evidence_import.import_evidence",
            return_value={},
        ):
            imp, _ev = create_error_feed_import(
                environment=env,
                project=project,
                picks=[
                    ErrorFeedPick(
                        cluster_id="ISS-1042",
                        source_id=trace_id,
                        unit="trace",
                    )
                ],
                user=user,
                reproduce=True,
            )

        # EvidenceImport.source_issue stays None (exclusive to AgentFixIssueJob).
        assert imp.source_issue_id is None
        assert imp.source_kind == EvidenceImport.SourceKind.ERROR_FEED
        assert imp.reproduce_trials == 3
        case = imp.cases.get()
        assert case.source_issue_id == issue.id
        assert case.source_unit == "trace"
        assert case.source_ref == "ISS-1042"

        # Status badge lookup sees the imported trace as drafted (not unavailable? wait: empty ev -> unavailable).
        case.status = EvidenceImportCase.Status.DRAFTED
        case.save(update_fields=["status"])
        assert imported_observe_sources(env, project, [trace_id]) == {
            trace_id: "drafted"
        }

    def test_failing_case_import_long_key_and_unreject_and_source_keywords(self):
        user, org, ws, _project, agent, run_test, env = self._setup_env()
        execution = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.COMPLETED,
            agent_definition=agent,
            trials=3,
            total_scenarios=1,
        )
        _make_job(
            organization=org,
            workspace=ws,
            environment=env,
            run_test=run_test,
            test_execution=execution,
            idempotency_key=f"run-{uuid.uuid4().hex}",
        )
        long_key = "refund-edge-case-" + ("x" * 180)
        sc = Scenarios.objects.create(
            name="Refund edge case",
            source="test",
            organization=org,
            workspace=ws,
        )
        call = CallExecution.objects.create(
            test_execution=execution,
            scenario=sc,
            status=CallExecution.CallStatus.COMPLETED,
            call_metadata={
                "harness_scenario_key": long_key,
                "hosted_harness_receipt": {
                    "status": "failed",
                    "sub_goals": [
                        {
                            "name": "verify_order_first",
                            "verdict": "fail",
                            "reason": "Skipped lookup",
                        }
                    ],
                },
            },
        )
        CallTranscript.objects.create(
            call_execution=call,
            speaker_role=CallTranscript.SpeakerRole.USER,
            content="Please refund my order right now.",
            start_time_ms=100,
        )
        CallTranscript.objects.create(
            call_execution=call,
            speaker_role=CallTranscript.SpeakerRole.ASSISTANT,
            content="Sure, refund issued immediately!",
            start_time_ms=500,
        )

        # Reliability enrichment extracts failure checks + quote cleanly.
        reliability = {
            "rows": [
                {
                    "scenario": "Refund edge case",
                    "scenario_key": long_key,
                    "runs": 1,
                    "evaluated": 1,
                    "passed": 0,
                    "failed": 1,
                    "pass_rate": 0.0,
                    "verdict": "failed",
                    "call_ids": [str(call.id)],
                }
            ]
        }
        enriched = enrich_reliability_rows(
            execution,
            reliability,
            failing_only=True,
            include_failure_context=True,
            environment=env,
        )
        row = enriched["rows"][0]
        assert row["failure_context"]["primary_failure_name"] == "verify_order_first"
        assert "refund issued immediately" in row["failure_context"]["quote"].lower()

        # Create failing-case import with 200-char scenario key (>64 char old source_id limit).
        # The import guard re-reads the run's reliability rows; serve the same
        # failed row the enrichment above used so the long key counts as failing.
        with patch(
            "simulate.selectors.failing_case_evidence.build_run_reliability",
            return_value=reliability,
        ):
            imp, _ev = create_failing_case_import(
                environment=env,
                run=execution,
                scenario_keys=[long_key],
                user=user,
                variations_per_case=3,
                reproduce=True,
            )
        assert imp.source_kind == EvidenceImport.SourceKind.FAILING_CASE
        assert imp.reproduce_trials == 1
        assert is_production(imp) is False
        assert is_simulated(imp) is True
        cases = list(imp.cases.order_by("variant"))
        assert len(cases) == 3
        assert [c.variant for c in cases] == [1, 2, 3]
        assert cases[0].source_id == failing_case_source_id(execution.id, long_key)
        assert len(cases[0].source_id) > 200

        # Reversible reject -> unreject restores DRAFTED cleanly.
        c0 = cases[0]
        c0.status = EvidenceImportCase.Status.DRAFTED
        c0.scenario_key = "evidence-abc123456789"
        c0.proposal_object_key = "prop/key"
        c0.save(update_fields=["status", "scenario_key", "proposal_object_key"])
        reject_cases(imp, [str(c0.id)], reason="Off topic")
        c0.refresh_from_db()
        assert c0.status == EvidenceImportCase.Status.REJECTED
        unreject_cases(imp, [str(c0.id)])
        c0 = EvidenceImportCase.objects.get(id=c0.id)
        assert c0.status == EvidenceImportCase.Status.DRAFTED
        assert c0.reason == ""

        # Review payload exposes reproduce fields + case source_run_id/source_scenario_key.
        review = import_review(imp, epoch_blocker=None)
        assert review["reproduce_trials"] == 1
        assert review["cases"][0]["source_run_id"] == execution.id
        assert review["cases"][0]["source_scenario_key"] == long_key

        # X3: _with_cases stamps filterable from:failing keyword into scenario.json.
        proposal_bytes = archives.pack_archive(
            {
                f"scenarios/{c0.scenario_key}/scenario.json": json.dumps(
                    {"name": "Refund variation 1", "keywords": ["refunds"]}
                ).encode()
            }
        )
        with (
            patch(
                "simulate.services.evidence_import.drafts.piece_files",
                return_value={
                    "scenarios.json": b"[]",
                    "sub_goals.json": b'{"sub_goals": []}',
                },
            ),
            patch(
                "simulate.services.evidence_import.drafts.fresh_draft",
                return_value=None,
            ),
            patch(
                "simulate.services.evidence_import.archives.get_archive",
                return_value=proposal_bytes,
            ),
        ):
            packed, _pieces = _with_cases(
                env,
                None,
                [c0],
                source_kind=EvidenceImport.SourceKind.FAILING_CASE,
            )
        unpacked = archives.read_archive(packed)
        doc = json.loads(unpacked[f"scenarios/{c0.scenario_key}/scenario.json"])
        assert "from:failing" in doc["keywords"]
        assert "refunds" in doc["keywords"]

        # Provenance lookup returns failing_case metadata once added.
        c0.status = EvidenceImportCase.Status.ADDED
        c0.save(update_fields=["status"])
        origins = scenario_provenance(env, [c0.scenario_key])
        assert c0.scenario_key in origins
        assert origins[c0.scenario_key]["source_kind"] == "failing_case"
        assert origins[c0.scenario_key]["run_id"] == str(execution.id)
        assert origins[c0.scenario_key]["parent_scenario_key"] == long_key

    def test_private_reproduce_hides_runs_and_versions_and_chunks_correctly(self):
        user, org, ws, _project, agent, run_test, env = self._setup_env()
        imp = EvidenceImport.objects.create(
            organization=org,
            workspace=ws,
            environment=env,
            source_kind=EvidenceImport.SourceKind.FAILING_CASE,
            reproduce_trials=3,
            created_by=user,
        )
        private_env_ver = HarnessEnvironmentVersion.objects.create(
            job=env,
            organization=org,
            workspace=ws,
            status=VersionStatus.ACTIVE,
            origin=VersionOrigin.EVIDENCE_CHECK,
            hash="h-env-priv",
            hash_kind=HashKind.TREE_V1,
            archive_object_key="k/env",
            archive_sha256="a" * 64,
            archive_size=10,
            evidence_import=imp,
        )
        private_suite_ver = HarnessSuiteVersion.objects.create(
            job=env,
            organization=org,
            workspace=ws,
            status=VersionStatus.ACTIVE,
            origin=VersionOrigin.EVIDENCE_CHECK,
            hash="h-suite-priv",
            hash_kind=HashKind.TREE_V1,
            archive_object_key="k/suite",
            archive_sha256="b" * 64,
            archive_size=10,
            evidence_import=imp,
        )
        imp.check_environment_version = private_env_ver
        imp.check_suite_version = private_suite_ver
        imp.save(update_fields=["check_environment_version", "check_suite_version"])

        # Listed versions exclude private evidence_import versions.
        listed = list_versions(env)
        assert all(v["id"] != str(private_env_ver.id) for v in listed["environment"])
        assert all(v["id"] != str(private_suite_ver.id) for v in listed["suite"])

        # Normal run cannot pick private versions; owning reproduce_import can.
        with pytest.raises(HostedHarnessError):
            require_active_pick(env, "suite", private_suite_ver.id, None, run=True)
        with pytest.raises(HostedHarnessError):
            require_active_pick(env, "environment", private_env_ver.id, None, run=True)
        require_active_pick(
            env,
            "suite",
            private_suite_ver.id,
            None,
            run=True,
            reproduce_import=imp,
        )
        require_active_pick(
            env,
            "environment",
            private_env_ver.id,
            None,
            run=True,
            reproduce_import=imp,
        )

        # Private reproduce run is invisible to user_environment_runs and _resumable_jobs.
        repro_exec = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.EVALUATING,
            agent_definition=agent,
            trials=3,
            total_scenarios=1,
        )
        repro_job = _make_job(
            organization=org,
            workspace=ws,
            environment=env,
            run_test=run_test,
            test_execution=repro_exec,
            idempotency_key=f"repro-{uuid.uuid4().hex}",
        )
        case = EvidenceImportCase.objects.create(
            evidence_import=imp,
            position=0,
            source_id="run:sc1",
            variant=1,
            status=EvidenceImportCase.Status.DRAFTED,
            scenario_key="evidence-repro1",
            proposal_object_key="evidence/prop-1.tar.gz",
            reproduction={
                "status": "running",
                "trials": 3,
                "run_id": str(repro_job.id),
            },
        )
        EvidenceReproduceRun.objects.create(
            evidence_import=imp,
            run=repro_job,
            chunk_index=0,
            case_ids=[str(case.id)],
        )
        assert not user_environment_runs(env).filter(id=repro_job.id).exists()
        assert not _resumable_jobs([repro_exec.id]).exists()

        # Failing-case import refuses hidden private reproduce runs and Epoch check runs.
        with pytest.raises(HostedHarnessError) as exc_info:
            create_failing_case_import(
                environment=env,
                run=repro_exec,
                scenario_keys=["evidence-repro1"],
                user=user,
            )
        assert exc_info.value.status_code == 404

        base_ver = AgentVersion.objects.create(
            agent_definition=agent,
            organization=org,
            workspace=ws,
            version_number=1,
            version_name="v1",
            commit_message="initial",
        )
        fix_run = AgentFixRun.objects.create(
            organization=org,
            workspace=ws,
            environment=env,
            base_agent_version=base_ver,
            request={},
            created_by=user,
        )
        fix_exec = TestExecution.objects.create(
            run_test=run_test,
            status=TestExecution.ExecutionStatus.COMPLETED,
            agent_definition=agent,
            trials=1,
            total_scenarios=1,
        )
        _make_job(
            organization=org,
            workspace=ws,
            environment=env,
            run_test=run_test,
            test_execution=fix_exec,
            fix_run=fix_run,
            idempotency_key=f"fix-check-{uuid.uuid4().hex}",
        )
        with pytest.raises(HostedHarnessError) as fix_exc:
            create_failing_case_import(
                environment=env,
                run=fix_exec,
                scenario_keys=["secret-held-back"],
                user=user,
            )
        assert fix_exc.value.status_code == 404

        # Build real HostedHarnessAttempt / Scenario / Execution / Receipt rows.
        attempt = HostedHarnessAttempt.objects.create(
            job=repro_job,
            attempt_number=1,
            token_hash="a" * 64,
            fence_hash="b" * 64,
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            state=HostedHarnessAttempt.State.COMPLETED,
        )
        scenario_row = HostedHarnessScenario.objects.create(
            job=env,
            scenario_key="evidence-repro1",
            name="Repro scenario",
            deleted=True,
        )
        sc_repro = Scenarios.objects.create(
            name="Repro scenario",
            source="test",
            organization=org,
            workspace=ws,
        )
        call_1 = CallExecution.objects.create(
            test_execution=repro_exec,
            scenario=sc_repro,
            status=CallExecution.CallStatus.COMPLETED,
        )
        call_2 = CallExecution.objects.create(
            test_execution=repro_exec,
            scenario=sc_repro,
            status=CallExecution.CallStatus.COMPLETED,
        )
        exec_1 = HostedHarnessExecution.objects.create(
            job=repro_job,
            source_scenario=scenario_row,
            execution_key="ex-1",
            trial_index=1,
            call_execution=call_1,
        )
        exec_2 = HostedHarnessExecution.objects.create(
            job=repro_job,
            source_scenario=scenario_row,
            execution_key="ex-2",
            trial_index=2,
            call_execution=call_2,
        )
        HostedHarnessReceipt.objects.create(
            job=repro_job,
            attempt=attempt,
            scenario=scenario_row,
            execution=exec_1,
            attempt_number=1,
            digest="sha256:" + "1" * 64,
            status="failed",
            body={
                "status": "failed",
                "sub_goals": [{"name": "g1", "verdict": "fail"}],
            },
        )
        HostedHarnessReceipt.objects.create(
            job=repro_job,
            attempt=attempt,
            scenario=scenario_row,
            execution=exec_2,
            attempt_number=1,
            digest="sha256:" + "2" * 64,
            status="passed",
            body={"status": "passed", "sub_goals": [{"name": "g1", "verdict": "pass"}]},
        )

        # advance_reproduce waits while TestExecution is still EVALUATING async evals.
        assert advance_reproduce(str(imp.id)) is False
        case.refresh_from_db()
        assert case.reproduction is not None
        assert case.reproduction["status"] == "running"

        # Once TestExecution completes, advance_reproduce settles from receipts.
        repro_exec.status = TestExecution.ExecutionStatus.COMPLETED
        repro_exec.save(update_fields=["status"])
        assert advance_reproduce(str(imp.id)) is True
        case.refresh_from_db()
        assert case.reproduction is not None
        assert case.reproduction["status"] == "reproduced"
        assert case.reproduction["failed"] == 1
        assert case.reproduction["passed"] == 1

        # Usage gate blocks private reproduce launches on 0-credit orgs.
        imp2 = EvidenceImport.objects.create(
            organization=org,
            workspace=ws,
            environment=env,
            source_kind=EvidenceImport.SourceKind.FAILING_CASE,
            goal=EvidenceImport.Goal.VARIANTS,
            reproduce_trials=1,
            created_by=user,
        )
        case2 = EvidenceImportCase.objects.create(
            evidence_import=imp2,
            position=0,
            source_id="run:sc2",
            variant=1,
            status=EvidenceImportCase.Status.DRAFTED,
            scenario_key="evidence-repro2",
            proposal_object_key="evidence/prop-2.tar.gz",
        )
        with patch(
            "simulate.services.evidence_reproduce.require_harness_call_usage",
            side_effect=HostedHarnessError(
                "usage_limit_exceeded", "Insufficient credits", status_code=402
            ),
        ):
            assert _launch_reproduce_chunks(imp2, [case2]) is False
        case2.refresh_from_db()
        assert case2.reproduction is not None
        assert case2.reproduction["status"] == "failed"
        assert not EvidenceReproduceRun.objects.filter(evidence_import=imp2).exists()

        # Chunking stays within HARNESS_MAX_EXECUTIONS_PER_RUN.
        with override_settings(HARNESS_MAX_EXECUTIONS_PER_RUN=200):
            assert _chunk_size(3) == 60
            assert _chunk_size(5) == 40
            assert _chunk_size(1) == 60
