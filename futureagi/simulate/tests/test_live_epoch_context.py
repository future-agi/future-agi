"""Tests for run.epoch context resolution, step mapping, O(1) queries, and cache freshness."""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status

from accounts.models import Organization, User, Workspace
from conftest import WorkspaceAwareAPIClient
from model_hub.models.ai_model import AIModel
from simulate.constants.live_view import LiveEpochStep
from simulate.models import (
    AgentDefinition,
    AgentFixCandidate,
    AgentFixIssueJob,
    AgentFixRun,
    AgentVersion,
    EvidenceImport,
    HostedHarnessJob,
)
from simulate.pydantic_schemas.agent_fix import (
    EngineReport,
    FixDiagnosis,
    FixRequest,
    FixStep,
    Surface,
)
from simulate.selectors.live_epoch import (
    live_epoch_url,
    resolve_live_epoch,
    resolve_live_epoch_step,
)
from simulate.selectors.live_run import (
    build_live_run_snapshot,
    live_run_snapshot_epoch_cache_key,
    scoped_live_execution,
)
from simulate.serializers.live_view import (
    LiveRunEpochSerializer,
    LiveRunSnapshotSerializer,
)
from simulate.services.agent_fix_engine import apply_report
from simulate.services.agent_fix_runs import close_fix_run
from simulate.testing.fake_guest import load_script
from simulate.tests.test_fake_guest import _create_run_for_script
from tracer.models.project import Project
from tracer.models.trace_error_analysis import TraceErrorGroup

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clear_snapshot_cache():
    cache.clear()
    yield
    cache.clear()


def _create_agent_version(
    organization: Organization,
    workspace: Workspace,
    *,
    version_number: int = 1,
) -> AgentVersion:
    definition = AgentDefinition.no_workspace_objects.create(
        agent_name=f"Epoch Agent {uuid.uuid4().hex[:8]}",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+15551230000",
        inbound=True,
        description="Epoch test agent",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    return AgentVersion.no_workspace_objects.create(
        agent_definition=definition,
        organization=organization,
        workspace=workspace,
        version_number=version_number,
        version_name=f"v{version_number}",
        description="Epoch test version",
        commit_message="Initial test version",
        status=AgentVersion.StatusChoices.ACTIVE,
    )


def _create_fix_run(
    run_job: HostedHarnessJob,
    *,
    base_agent_version: AgentVersion,
    state: str = AgentFixRun.State.RUNNING,
    step: str = FixStep.REPRODUCE.value,
    stage: str = "Reproduce",
    diagnosis: dict[str, Any] | None = None,
    request_overrides: dict[str, Any] | None = None,
    retried_from: AgentFixRun | None = None,
) -> AgentFixRun:
    assert run_job.environment is not None
    request_payload = FixRequest(
        target_scenario_keys=["case-001"],
        failing_sub_goals=["refund_verified"],
        surfaces=[Surface.PROMPT],
        budget_usd=5.0,
        max_minutes=30,
    ).model_dump(mode="json")
    if request_overrides:
        request_payload.update(request_overrides)
    return AgentFixRun.no_workspace_objects.create(
        organization_id=run_job.organization_id,
        workspace_id=run_job.workspace_id,
        environment=run_job.environment,
        source_run=run_job,
        base_agent_version=base_agent_version,
        retried_from=retried_from,
        state=state,
        step=step,
        stage=stage,
        diagnosis=diagnosis,
        request=request_payload,
        started_at=timezone.now(),
    )


def _attach_fix_run(
    run_job: HostedHarnessJob,
    fix_run: AgentFixRun,
    *,
    fix_label: str = "baseline-r1",
) -> HostedHarnessJob:
    HostedHarnessJob.no_workspace_objects.filter(id=run_job.id).update(
        fix_run=fix_run,
        fix_label=fix_label,
    )
    run_job.refresh_from_db()
    return run_job


def _create_issue_link(
    fix_run: AgentFixRun,
    *,
    cluster_id: str | None = "S-REFUND-1",
) -> tuple[AgentFixIssueJob, TraceErrorGroup | None]:
    project = Project.objects.create(
        name=f"Epoch Project {uuid.uuid4().hex[:6]}",
        organization_id=fix_run.organization_id,
        workspace_id=fix_run.workspace_id,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    issue = (
        TraceErrorGroup.objects.create(
            project=project,
            cluster_id=cluster_id,
            error_type="investigation_finding",
            title="Refund quoted twice",
            target_type="error_feed",
        )
        if cluster_id is not None
        else None
    )
    evidence_import = EvidenceImport.no_workspace_objects.create(
        organization_id=fix_run.organization_id,
        workspace_id=fix_run.workspace_id,
        environment_id=fix_run.environment_id,
        project=project,
        source_kind=EvidenceImport.SourceKind.SESSION,
        source_issue=issue,
    )
    issue_job = AgentFixIssueJob.no_workspace_objects.create(
        organization_id=fix_run.organization_id,
        workspace_id=fix_run.workspace_id,
        environment_id=fix_run.environment_id,
        evidence_import=evidence_import,
        fix_run=fix_run,
    )
    return issue_job, issue


def _assert_live_epoch_url_safe(url: str, fix_run: AgentFixRun) -> None:
    expected = f"/dashboard/simulate/environments/{fix_run.environment_id}/improvements/{fix_run.id}"
    assert url == expected
    assert url.startswith("/")
    assert not url.startswith("//")
    assert "\\" not in url
    assert all(ord(character) > 0x1F and ord(character) != 0x7F for character in url)


class TestLiveEpochContextResolution:
    def test_non_epoch_run_returns_none_and_runs_zero_queries(
        self, auth_client, organization, workspace
    ):
        script = load_script("chat_code_agent_happy")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="non-epoch"
        )

        with CaptureQueriesContext(connection) as direct_queries:
            assert resolve_live_epoch(run_job) is None
        assert len(direct_queries) == 0

        execution = scoped_live_execution(
            test_execution_id=run_job.test_execution_id,
            organization=organization,
            workspace=workspace,
        )
        assert execution is not None
        snapshot = build_live_run_snapshot(execution)
        assert snapshot["run"]["epoch"] is None
        serializer = LiveRunSnapshotSerializer(data=snapshot)
        assert serializer.is_valid(), serializer.errors

        url = f"/simulate/v3/test-executions/{run_job.test_execution_id}/live/"
        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            response = auth_client.get(url)
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["run"]["epoch"] is None

    @pytest.mark.parametrize(
        ("step", "stage", "diagnosis", "fix_label", "expected_step"),
        [
            (
                FixStep.VARIATIONS.value,
                "",
                None,
                "variations",
                LiveEpochStep.VARIATIONS.value,
            ),
            (
                FixStep.REPRODUCE.value,
                "Reproduce",
                None,
                "baseline-r1",
                LiveEpochStep.REPRODUCE.value,
            ),
            (
                FixStep.SEARCH.value,
                "Diagnose",
                None,
                "baseline-r1",
                LiveEpochStep.DIAGNOSE.value,
            ),
            (
                FixStep.SEARCH.value,
                "Diagnose",
                {"causes": []},
                "c1-target",
                LiveEpochStep.SEARCH.value,
            ),
            (
                FixStep.SEARCH.value,
                "Screen · attempt 2",
                None,
                "c2-target",
                LiveEpochStep.SEARCH.value,
            ),
            (
                FixStep.VERIFY.value,
                "Verify · attempt 3",
                {"causes": ["missing refund guard"]},
                "c3-finalist-r1",
                LiveEpochStep.VERIFY.value,
            ),
        ],
    )
    def test_epoch_linked_run_maps_all_canonical_steps(
        self,
        auth_client,
        organization,
        workspace,
        step,
        stage,
        diagnosis,
        fix_label,
        expected_step,
    ):
        script = load_script("chat_code_agent_happy")
        run_job = _create_run_for_script(
            organization,
            workspace,
            script,
            key_prefix=f"epoch-step-{expected_step}-{uuid.uuid4().hex[:6]}",
        )
        base_version = _create_agent_version(organization, workspace)
        fix_run = _create_fix_run(
            run_job,
            base_agent_version=base_version,
            step=step,
            stage=stage,
            diagnosis=diagnosis,
        )
        _attach_fix_run(run_job, fix_run, fix_label=fix_label)

        url = f"/simulate/v3/test-executions/{run_job.test_execution_id}/live/"
        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            response = auth_client.get(url)
        assert response.status_code == status.HTTP_200_OK
        body = response.json()

        snapshot_serializer = LiveRunSnapshotSerializer(data=body)
        assert snapshot_serializer.is_valid(), snapshot_serializer.errors

        epoch = body["run"]["epoch"]
        assert epoch is not None
        assert epoch["fix_run_id"] == str(fix_run.id)
        assert epoch["issue_id"] is None
        assert epoch["step"] == expected_step
        _assert_live_epoch_url_safe(epoch["url"], fix_run)

    def test_diagnose_transitions_to_search_once_candidate_exists(
        self, organization, workspace
    ):
        script = load_script("chat_code_agent_happy")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="epoch-diagnose-candidate"
        )
        base_version = _create_agent_version(organization, workspace, version_number=1)
        candidate_version = _create_agent_version(
            organization, workspace, version_number=2
        )
        fix_run = _create_fix_run(
            run_job,
            base_agent_version=base_version,
            step=FixStep.SEARCH.value,
            stage="Diagnose",
            diagnosis=None,
        )
        _attach_fix_run(run_job, fix_run, fix_label="c1-target")

        assert resolve_live_epoch_step(fix_run) == LiveEpochStep.DIAGNOSE

        AgentFixCandidate.no_workspace_objects.create(
            fix_run=fix_run,
            attempt=1,
            agent_version=candidate_version,
            patch_object_key="patches/c1.diff",
            summary="Tighten refund prompt",
        )
        assert resolve_live_epoch_step(fix_run) == LiveEpochStep.SEARCH

    @pytest.mark.parametrize(
        "request_overrides",
        [
            {"outside_candidate": {"summary": "PR patch", "number": 1}},
            {
                "verify_change": {
                    "candidate_agent_version_id": str(uuid.uuid4()),
                    "summary": "Verify v2",
                    "number": 1,
                }
            },
        ],
    )
    def test_outside_attempt_and_verify_change_never_report_diagnose(
        self, organization, workspace, request_overrides
    ):
        script = load_script("chat_code_agent_happy")
        run_job = _create_run_for_script(
            organization,
            workspace,
            script,
            key_prefix=f"epoch-no-diagnose-{uuid.uuid4().hex[:6]}",
        )
        base_version = _create_agent_version(organization, workspace)
        fix_run = _create_fix_run(
            run_job,
            base_agent_version=base_version,
            step=FixStep.SEARCH.value,
            stage="Diagnose",
            diagnosis=None,
            request_overrides=request_overrides,
        )
        assert resolve_live_epoch_step(fix_run) == LiveEpochStep.SEARCH

    @pytest.mark.parametrize(
        ("step", "stage", "fix_label", "request_overrides", "expected_step"),
        [
            (
                FixStep.DONE.value,
                "done",
                "baseline-r1",
                None,
                LiveEpochStep.REPRODUCE,
            ),
            (
                FixStep.DONE.value,
                "done",
                "variations",
                None,
                LiveEpochStep.VARIATIONS,
            ),
            (
                FixStep.DONE.value,
                "done",
                "c2-target",
                None,
                LiveEpochStep.SEARCH,
            ),
            (
                FixStep.DONE.value,
                "done",
                "verify-candidate",
                None,
                LiveEpochStep.VERIFY,
            ),
            (
                FixStep.DONE.value,
                "done",
                "c1-finalist-r1",
                None,
                LiveEpochStep.VERIFY,
            ),
            (
                FixStep.DONE.value,
                "done",
                "",
                None,
                LiveEpochStep.VERIFY,
            ),
            (
                "",
                "",
                "",
                {"variations_pending": True},
                LiveEpochStep.VARIATIONS,
            ),
            (
                "",
                "",
                "",
                {
                    "verify_change": {
                        "candidate_agent_version_id": str(uuid.uuid4()),
                        "summary": "Verify v2",
                        "number": 1,
                    }
                },
                LiveEpochStep.VERIFY,
            ),
            ("", "", "", None, LiveEpochStep.REPRODUCE),
            ("", "Diagnose", "", None, LiveEpochStep.DIAGNOSE),
            ("", "Propose · attempt 1", "", None, LiveEpochStep.SEARCH),
            ("", "Select", "", None, LiveEpochStep.VERIFY),
        ],
    )
    def test_done_and_empty_step_fallbacks_validate_against_contract(
        self,
        organization,
        workspace,
        step,
        stage,
        fix_label,
        request_overrides,
        expected_step,
    ):
        script = load_script("chat_code_agent_happy")
        run_job = _create_run_for_script(
            organization,
            workspace,
            script,
            key_prefix=f"epoch-fallback-{uuid.uuid4().hex[:6]}",
        )
        base_version = _create_agent_version(organization, workspace)
        fix_run = _create_fix_run(
            run_job,
            base_agent_version=base_version,
            state=AgentFixRun.State.READY
            if step == FixStep.DONE.value
            else AgentFixRun.State.QUEUED,
            step=step,
            stage=stage,
            request_overrides=request_overrides,
        )
        _attach_fix_run(run_job, fix_run, fix_label=fix_label)

        epoch = resolve_live_epoch(run_job)
        assert epoch is not None
        assert epoch["step"] == expected_step.value
        serializer = LiveRunEpochSerializer(data=epoch)
        assert serializer.is_valid(), serializer.errors

    def test_issue_id_populated_and_absent_variants(
        self, auth_client, organization, workspace
    ):
        script = load_script("chat_code_agent_happy")
        run_with_issue = _create_run_for_script(
            organization, workspace, script, key_prefix="epoch-with-issue"
        )
        base_version = _create_agent_version(organization, workspace)
        fix_with_issue = _create_fix_run(
            run_with_issue,
            base_agent_version=base_version,
            step=FixStep.REPRODUCE.value,
            stage="Reproduce",
        )
        _create_issue_link(fix_with_issue, cluster_id="S-REFUND-42")
        _attach_fix_run(run_with_issue, fix_with_issue, fix_label="baseline-r1")

        url = f"/simulate/v3/test-executions/{run_with_issue.test_execution_id}/live/"
        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            response = auth_client.get(url)
        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["run"]["epoch"] == {
            "fix_run_id": str(fix_with_issue.id),
            "issue_id": "S-REFUND-42",
            "step": LiveEpochStep.REPRODUCE.value,
            "url": live_epoch_url(fix_with_issue),
        }
        serializer = LiveRunSnapshotSerializer(data=body)
        assert serializer.is_valid(), serializer.errors

        run_without_source_issue = _create_run_for_script(
            organization, workspace, script, key_prefix="epoch-non-issue-import"
        )
        fix_non_issue_import = _create_fix_run(
            run_without_source_issue,
            base_agent_version=base_version,
            state=AgentFixRun.State.READY,
            step=FixStep.VERIFY.value,
            stage="Verify",
        )
        _create_issue_link(fix_non_issue_import, cluster_id=None)
        _attach_fix_run(
            run_without_source_issue, fix_non_issue_import, fix_label="c1-finalist-r1"
        )
        epoch_non_issue = resolve_live_epoch(run_without_source_issue)
        assert epoch_non_issue is not None
        assert epoch_non_issue["issue_id"] is None

    def test_issue_id_inherited_across_retry_lineage(self, organization, workspace):
        script = load_script("chat_code_agent_happy")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="epoch-retry-lineage"
        )
        base_version = _create_agent_version(organization, workspace)
        original_fix = _create_fix_run(
            run_job,
            base_agent_version=base_version,
            state=AgentFixRun.State.FAILED,
            step=FixStep.REPRODUCE.value,
            stage="Reproduce",
        )
        _create_issue_link(original_fix, cluster_id="S-RETRY-7")
        retried_fix = _create_fix_run(
            run_job,
            base_agent_version=base_version,
            state=AgentFixRun.State.RUNNING,
            step=FixStep.SEARCH.value,
            stage="Screen · attempt 1",
            retried_from=original_fix,
        )
        _attach_fix_run(run_job, retried_fix, fix_label="c1-target")

        execution = scoped_live_execution(
            test_execution_id=run_job.test_execution_id,
            organization=organization,
            workspace=workspace,
        )
        assert execution is not None
        snapshot = build_live_run_snapshot(execution)
        assert snapshot["run"]["epoch"] == {
            "fix_run_id": str(retried_fix.id),
            "issue_id": "S-RETRY-7",
            "step": LiveEpochStep.SEARCH.value,
            "url": live_epoch_url(retried_fix),
        }

    def test_issue_id_follows_merge_redirect_and_clears_when_deleted(
        self, organization, workspace
    ):
        script = load_script("chat_code_agent_happy")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="epoch-issue-redirect"
        )
        base_version = _create_agent_version(organization, workspace)
        fix_run = _create_fix_run(
            run_job,
            base_agent_version=base_version,
            step=FixStep.REPRODUCE.value,
            stage="Reproduce",
        )
        _, source_issue = _create_issue_link(fix_run, cluster_id="S-OLD-1")
        assert source_issue is not None
        _attach_fix_run(run_job, fix_run, fix_label="baseline-r1")

        target_issue = TraceErrorGroup.objects.create(
            project=source_issue.project,
            cluster_id="S-MERGED-9",
            error_type="investigation_finding",
            title="Merged refund issue",
            target_type="error_feed",
        )
        TraceErrorGroup.all_objects.filter(id=source_issue.id).update(
            deleted=True,
            redirect_to=target_issue,
        )
        epoch_redirected = resolve_live_epoch(run_job)
        assert epoch_redirected is not None
        assert epoch_redirected["issue_id"] == "S-MERGED-9"

        TraceErrorGroup.all_objects.filter(id=target_issue.id).update(deleted=True)
        epoch_deleted_issue = resolve_live_epoch(run_job)
        assert epoch_deleted_issue is not None
        assert epoch_deleted_issue["issue_id"] is None

    def test_soft_deleted_fix_run_returns_none_epoch(self, organization, workspace):
        script = load_script("chat_code_agent_happy")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="epoch-deleted-fix"
        )
        base_version = _create_agent_version(organization, workspace)
        fix_run = _create_fix_run(run_job, base_agent_version=base_version)
        _attach_fix_run(run_job, fix_run, fix_label="baseline-r1")

        AgentFixRun.all_objects.filter(id=fix_run.id).update(deleted=True)

        execution = scoped_live_execution(
            test_execution_id=run_job.test_execution_id,
            organization=organization,
            workspace=workspace,
        )
        assert execution is not None
        assert build_live_run_snapshot(execution)["run"]["epoch"] is None
        assert resolve_live_epoch(run_job) is None


class TestLiveEpochQueryBudgetAndCacheInvalidation:
    def test_epoch_snapshot_preserves_o1_query_count_and_is_strictly_read_only(
        self, auth_client, organization, workspace
    ):
        small_job = _create_run_for_script(
            organization,
            workspace,
            load_script("chat_code_agent_happy"),
            key_prefix="epoch-o1-small",
        )
        large_job = _create_run_for_script(
            organization,
            workspace,
            load_script("voice_vapi_happy"),
            key_prefix="epoch-o1-large",
        )
        base_version = _create_agent_version(organization, workspace)

        small_fix = _create_fix_run(
            small_job,
            base_agent_version=base_version,
            step=FixStep.REPRODUCE.value,
            stage="Reproduce",
        )
        _create_issue_link(small_fix, cluster_id="S-SMALL-1")
        _attach_fix_run(small_job, small_fix, fix_label="baseline-r1")

        large_fix = _create_fix_run(
            large_job,
            base_agent_version=base_version,
            step=FixStep.VERIFY.value,
            stage="Verify · attempt 2",
        )
        _create_issue_link(large_fix, cluster_id="S-LARGE-2")
        _attach_fix_run(large_job, large_fix, fix_label="c2-finalist-r1")

        def _measure_snapshot_queries(job: HostedHarnessJob) -> list[str]:
            execution = scoped_live_execution(
                test_execution_id=job.test_execution_id,
                organization=organization,
                workspace=workspace,
            )
            assert execution is not None
            with CaptureQueriesContext(connection) as epoch_only_queries:
                epoch = resolve_live_epoch(execution.hosted_harness_job)
            assert epoch is not None
            assert len(epoch_only_queries) == 0, [
                entry["sql"] for entry in epoch_only_queries
            ]

            with CaptureQueriesContext(connection) as snapshot_queries:
                snapshot = build_live_run_snapshot(execution)
            assert snapshot["run"]["epoch"] == epoch
            serializer = LiveRunSnapshotSerializer(data=snapshot)
            assert serializer.is_valid(), serializer.errors
            return [entry["sql"] for entry in snapshot_queries]

        small_sql = _measure_snapshot_queries(small_job)
        large_sql = _measure_snapshot_queries(large_job)

        assert len(small_sql) == len(large_sql)
        assert len(large_sql) <= 8
        for statement in small_sql + large_sql:
            normalized = statement.lstrip().upper()
            assert not normalized.startswith(("INSERT", "UPDATE", "DELETE")), statement

        # Verify warm Redis cache hit over HTTP stays at 2 SQL queries (middleware + scoped load).
        url = f"/simulate/v3/test-executions/{small_job.test_execution_id}/live/"
        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            warm_response = auth_client.get(url)
            assert warm_response.status_code == status.HTTP_200_OK
            with CaptureQueriesContext(connection) as hit_queries:
                cached_response = auth_client.get(url)
            assert cached_response.status_code == status.HTTP_200_OK
            assert len(hit_queries) == 2, [entry["sql"] for entry in hit_queries]
            assert cached_response.json()["run"]["epoch"]["issue_id"] == "S-SMALL-1"

        # Non-issue epoch loaded via scoped_live_execution also runs 0 extra queries
        # (reverse OneToOne NULL is cached by select_related).
        no_issue_job = _create_run_for_script(
            organization,
            workspace,
            load_script("chat_code_agent_happy"),
            key_prefix="epoch-o1-no-issue",
        )
        no_issue_fix = _create_fix_run(
            no_issue_job,
            base_agent_version=base_version,
            step=FixStep.SEARCH.value,
            stage="Propose · attempt 1",
        )
        _attach_fix_run(no_issue_job, no_issue_fix, fix_label="c1-target")
        no_issue_execution = scoped_live_execution(
            test_execution_id=no_issue_job.test_execution_id,
            organization=organization,
            workspace=workspace,
        )
        assert no_issue_execution is not None
        with CaptureQueriesContext(connection) as no_issue_queries:
            no_issue_epoch = resolve_live_epoch(no_issue_execution.hosted_harness_job)
        assert len(no_issue_queries) == 0, [entry["sql"] for entry in no_issue_queries]
        assert no_issue_epoch == {
            "fix_run_id": str(no_issue_fix.id),
            "issue_id": None,
            "step": LiveEpochStep.SEARCH.value,
            "url": live_epoch_url(no_issue_fix),
        }

    def test_cache_invalidates_when_fix_run_advances_and_closes(
        self,
        auth_client,
        organization,
        workspace,
        django_capture_on_commit_callbacks,
    ):
        script = load_script("chat_code_agent_happy")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="epoch-cache-advance"
        )
        base_version = _create_agent_version(organization, workspace)
        fix_run = _create_fix_run(
            run_job,
            base_agent_version=base_version,
            step=FixStep.REPRODUCE.value,
            stage="Reproduce",
        )
        _create_issue_link(fix_run, cluster_id="S-LIVE-5")
        _attach_fix_run(run_job, fix_run, fix_label="baseline-r1")

        url = f"/simulate/v3/test-executions/{run_job.test_execution_id}/live/"
        epoch_cache_key = live_run_snapshot_epoch_cache_key(run_job.test_execution_id)

        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            initial_response = auth_client.get(url)
            assert initial_response.status_code == status.HTTP_200_OK
            assert (
                initial_response.json()["run"]["epoch"]["step"]
                == LiveEpochStep.REPRODUCE.value
            )

            epoch_before_diagnose = cache.get(epoch_cache_key)
            with django_capture_on_commit_callbacks(execute=True):
                apply_report(
                    fix_run,
                    EngineReport(stage="Diagnose", step=FixStep.SEARCH),
                )
            assert cache.get(epoch_cache_key) != epoch_before_diagnose

            diagnose_response = auth_client.get(url)
            assert diagnose_response.status_code == status.HTTP_200_OK
            assert (
                diagnose_response.json()["run"]["epoch"]["step"]
                == LiveEpochStep.DIAGNOSE.value
            )

            epoch_before_search = cache.get(epoch_cache_key)
            with django_capture_on_commit_callbacks(execute=True):
                apply_report(
                    fix_run,
                    EngineReport(
                        stage="Diagnose",
                        step=FixStep.SEARCH,
                        diagnosis=FixDiagnosis(causes=["Missing tool validation"]),
                    ),
                )
            assert cache.get(epoch_cache_key) != epoch_before_search

            search_response = auth_client.get(url)
            assert search_response.status_code == status.HTTP_200_OK
            assert (
                search_response.json()["run"]["epoch"]["step"]
                == LiveEpochStep.SEARCH.value
            )

            epoch_before_verify = cache.get(epoch_cache_key)
            with django_capture_on_commit_callbacks(execute=True):
                apply_report(
                    fix_run,
                    EngineReport(stage="Verify · attempt 1", step=FixStep.VERIFY),
                )
            assert cache.get(epoch_cache_key) != epoch_before_verify

            verify_response = auth_client.get(url)
            assert verify_response.status_code == status.HTTP_200_OK
            assert (
                verify_response.json()["run"]["epoch"]["step"]
                == LiveEpochStep.VERIFY.value
            )

            epoch_before_close = cache.get(epoch_cache_key)
            with (
                patch(
                    "simulate.services.agent_fix_runs.cancel_hosted_harness_gateway_workflow"
                ),
                patch("simulate.services.agent_fix_variations.stop_writing"),
                django_capture_on_commit_callbacks(execute=True),
            ):
                close_fix_run(fix_run.id, AgentFixRun.State.STOPPED)
            assert cache.get(epoch_cache_key) != epoch_before_close

    def test_cross_org_caller_cannot_read_epoch_snapshot(self, organization, workspace):
        script = load_script("chat_code_agent_happy")
        run_job = _create_run_for_script(
            organization, workspace, script, key_prefix="epoch-cross-org"
        )
        base_version = _create_agent_version(organization, workspace)
        fix_run = _create_fix_run(run_job, base_agent_version=base_version)
        _create_issue_link(fix_run, cluster_id="S-SECRET-1")
        _attach_fix_run(run_job, fix_run, fix_label="baseline-r1")

        other_org = Organization.objects.create(name="Other Org Epoch Test")
        other_user = User.objects.create(
            email=f"other-epoch-{uuid.uuid4().hex[:6]}@example.com",
            organization=other_org,
        )
        other_workspace = Workspace.objects.create(
            name="Other Workspace",
            organization=other_org,
            created_by=other_user,
            is_default=True,
        )
        other_client = WorkspaceAwareAPIClient(workspace=other_workspace)
        other_client.force_authenticate(user=other_user)

        url = f"/simulate/v3/test-executions/{run_job.test_execution_id}/live/"
        with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
            response = other_client.get(url)
        assert response.status_code == status.HTTP_404_NOT_FOUND
