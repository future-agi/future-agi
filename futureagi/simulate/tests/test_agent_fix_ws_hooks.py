"""Commit-hook WebSocket event tests for Epoch lifecycle transitions."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.db import transaction

from simulate.models import (
    AgentFixIssueJob,
    AgentFixRun,
    EvidenceImport,
    HostedHarnessJob,
)
from simulate.pydantic_schemas.agent_fix import (
    Ending,
    EngineReport,
    FixStep,
)
from simulate.pydantic_schemas.agent_fix_issue import IssueJobEnding
from simulate.services import agent_fix_engine as engine
from simulate.services import agent_fix_issue as issue_jobs
from simulate.services import agent_fix_sandbox as sandbox
from simulate.services import agent_fix_variations as variations
from simulate.services.agent_fix_runs import (
    close_fix_run,
    create_fix_run,
    request_stop,
    schedule_org_queue_changed,
    set_fix_run_disposition,
)
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - fixtures
    KEYS,
    _fix_run,
    _run,
)
from simulate.tests.test_agent_fix_services import (
    any_suite_may_launch as any_suite_may_launch,
)
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - fixtures
    environment as environment,
)
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - fixtures
    source_run as source_run,
)
from simulate.tests.test_agent_fix_services import temporal as temporal
from simulate.tests.test_agent_fix_services import versioning_on as versioning_on
from simulate.tests.test_harness_versioning_backfill import storage as storage
from simulate.utils.websocket_notifications import schedule_epoch_update

pytestmark = pytest.mark.django_db


_EPOCH_EVENT_TYPES = frozenset(
    {"epoch_update", "epoch_queue_changed", "issue_epoch_update"}
)


def _captured_events(mock_layer: MagicMock) -> list[dict]:
    # Dual-emit publishes each environment-scoped event to both the
    # environment group (``epoch_updates_<org>_env_<env>``) and the legacy
    # org group (``epoch_updates_<org>``); count once per logical broadcast.
    # Environment status updates share the layer, so keep Epoch events only.
    return [
        call.args[1]["payload"]
        for call in mock_layer.group_send.call_args_list
        if "_env_" not in call.args[0]
        and call.args[1]["payload"].get("type") in _EPOCH_EVENT_TYPES
    ]


class _FakeError(RuntimeError):
    pass


def test_rollback_emits_zero_events_and_commit_emits_one(
    source_run, django_capture_on_commit_callbacks
):
    fix_run = _fix_run(source_run, state=AgentFixRun.State.QUEUED)
    layer = MagicMock(group_send=AsyncMock())

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        with pytest.raises(_FakeError):
            with transaction.atomic():
                schedule_epoch_update(fix_run, event="state_changed")
                raise _FakeError("force rollback")
    assert _captured_events(layer) == []

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        with transaction.atomic():
            schedule_epoch_update(fix_run, event="state_changed")
    events = _captured_events(layer)
    assert len(events) == 1
    assert events[0]["type"] == "epoch_update"
    assert events[0]["data"]["fix_run_id"] == str(fix_run.id)
    assert events[0]["data"]["event"] == "state_changed"


def test_create_stop_disposition_and_close_emit_expected_events(
    source_run, user, django_capture_on_commit_callbacks
):
    layer = MagicMock(group_send=AsyncMock())
    mock_redis = MagicMock()
    mock_redis.set.return_value = True

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        patch(
            "simulate.utils.websocket_notifications._get_redis", return_value=mock_redis
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        fix_run = create_fix_run(
            source_run,
            base_version_id=source_run.agent_version_id,
            request={
                "target_scenario_keys": [KEYS[0]],
                "failing_sub_goals": ["refunded"],
                "surfaces": ["prompt"],
                "locked_paths": [],
                "budget_usd": 5.0,
                "max_minutes": 30,
            },
            user=user,
        )
        request_stop(fix_run)
        close_fix_run(fix_run.id, AgentFixRun.State.STOPPED)
        # Idempotent repeat close emits nothing new
        close_fix_run(fix_run.id, AgentFixRun.State.STOPPED)
        set_fix_run_disposition(
            fix_run, closed_as=AgentFixRun.ClosedAs.DISMISSED, user=user
        )
        # Same disposition emits nothing new
        set_fix_run_disposition(
            fix_run, closed_as=AgentFixRun.ClosedAs.DISMISSED, user=user
        )
        set_fix_run_disposition(fix_run, closed_as=None, user=user)

    events = _captured_events(layer)
    assert [e["data"]["event"] for e in events] == [
        "created",
        "state_changed",
        "state_changed",
        "disposition_changed",
        "disposition_changed",
    ]
    assert events[0]["data"]["state"] == "queued"
    assert events[1]["data"]["state"] == "stopping"
    assert events[2]["data"]["state"] == "stopped"


def test_claim_emits_on_promotion_and_queue_change_only_when_promoted(
    source_run, user, workspace, storage, settings, django_capture_on_commit_callbacks
):
    from simulate.tests.test_harness_versioning_runs import _versioned

    settings.AGENT_FIX_MAX_RUNNING = 1
    settings.AGENT_FIX_MAX_RUNNING_PER_ORG = 1

    env_2 = _versioned(user, workspace, "ws-queue-env-2", storage)
    env_3 = _versioned(user, workspace, "ws-queue-env-3", storage)
    queued_1 = _fix_run(source_run, state=AgentFixRun.State.QUEUED, started_at=None)
    queued_2 = AgentFixRun.no_workspace_objects.create(
        organization_id=env_2.organization_id,
        workspace_id=env_2.workspace_id,
        environment=env_2,
        source_run=source_run,
        base_agent_version_id=source_run.agent_version_id,
        state=AgentFixRun.State.QUEUED,
        request=queued_1.request,
    )
    running_blocker = AgentFixRun.no_workspace_objects.create(
        organization_id=env_3.organization_id,
        workspace_id=env_3.workspace_id,
        environment=env_3,
        source_run=source_run,
        base_agent_version_id=source_run.agent_version_id,
        state=AgentFixRun.State.RUNNING,
        started_at=queued_1.created_at,
        request=queued_1.request,
    )

    layer = MagicMock(group_send=AsyncMock())
    mock_redis = MagicMock()
    mock_redis.set.return_value = True

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        patch(
            "simulate.utils.websocket_notifications._get_redis", return_value=mock_redis
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        # Held back -> 0 events
        obs = sandbox.claim(str(queued_1.id))
        assert obs == sandbox.Observation.WAITING
    assert _captured_events(layer) == []

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        patch(
            "simulate.utils.websocket_notifications._get_redis", return_value=mock_redis
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        # Close blocker and claim queued_1 -> emits close state_changed + queue_changed,
        # then claim state_changed + queue_changed
        close_fix_run(running_blocker.id, AgentFixRun.State.READY)
        mock_redis.set.return_value = True
        obs = sandbox.claim(str(queued_1.id))
        assert obs is None

    events = _captured_events(layer)
    epoch_updates = [e for e in events if e["type"] == "epoch_update"]
    queue_updates = [e for e in events if e["type"] == "epoch_queue_changed"]
    assert any(
        e["data"]["fix_run_id"] == str(queued_1.id)
        and e["data"]["event"] == "state_changed"
        and e["data"]["state"] == "running"
        for e in epoch_updates
    )
    assert any(
        e["data"]["workspace_id"] == str(queued_2.workspace_id)
        and str(queued_2.id) in e["data"]["affected_fix_run_ids"]
        for e in queue_updates
    )


def test_schedule_org_queue_changed_defers_select_and_partitions_by_workspace(
    source_run, user, workspace, storage, django_capture_on_commit_callbacks
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from accounts.models import Workspace
    from simulate.tests.test_harness_versioning_runs import _versioned

    ws_2 = Workspace.no_workspace_objects.create(
        name="ws-queue-second",
        organization_id=workspace.organization_id,
        created_by=user,
    )
    env_1 = _versioned(user, workspace, "ws-q-1", storage)
    env_2 = _versioned(user, ws_2, "ws-q-2", storage)
    q1 = _fix_run(source_run, state=AgentFixRun.State.QUEUED, started_at=None)
    q2 = AgentFixRun.no_workspace_objects.create(
        organization_id=env_2.organization_id,
        workspace_id=ws_2.id,
        environment=env_2,
        source_run=source_run,
        base_agent_version_id=source_run.agent_version_id,
        state=AgentFixRun.State.QUEUED,
        request=q1.request,
    )
    layer = MagicMock(group_send=AsyncMock())
    mock_redis = MagicMock()
    mock_redis.set.return_value = True

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        patch(
            "simulate.utils.websocket_notifications._get_redis", return_value=mock_redis
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        with transaction.atomic():
            with CaptureQueriesContext(connection) as in_tx_queries:
                schedule_org_queue_changed(env_1.organization_id)
            assert len(in_tx_queries) == 0

    events = _captured_events(layer)
    by_ws = {
        e["data"]["workspace_id"]: e["data"]["affected_fix_run_ids"] for e in events
    }
    assert by_ws[str(workspace.id)] == [str(q1.id)]
    assert by_ws[str(ws_2.id)] == [str(q2.id)]


def test_apply_report_heartbeat_vs_stage_change_vs_ending(
    source_run, django_capture_on_commit_callbacks
):
    fix_run = _fix_run(
        source_run,
        state=AgentFixRun.State.RUNNING,
        stage="reproduce",
        step="reproduce",
    )
    layer = MagicMock(group_send=AsyncMock())

    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    # 1. Pure heartbeat: same stage, no step/plan/diagnosis/candidates/ending -> 0 events
    # and zero AgentFixCandidate queries.
    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
        CaptureQueriesContext(connection) as heartbeat_queries,
    ):
        engine.apply_report(
            fix_run,
            EngineReport(stage="reproduce", summary="still thinking"),
        )
    assert _captured_events(layer) == []
    assert not any("agentfixcandidate" in q["sql"].lower() for q in heartbeat_queries)

    # 2. Stage change -> 1 stage_changed event
    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        engine.apply_report(
            fix_run,
            EngineReport(stage="search", step=FixStep.SEARCH, summary="searching"),
        )
    events = _captured_events(layer)
    assert len(events) == 1
    assert events[0]["data"]["event"] == "stage_changed"
    assert events[0]["data"]["stage"] == "search"
    assert events[0]["data"]["step"] == "search"

    # 3. Ending -> state_changed emitted via close_fix_run
    layer.group_send.reset_mock()
    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        engine.apply_report(
            fix_run,
            EngineReport(
                stage="done",
                step=FixStep.DONE,
                ending=Ending.NO_IMPROVEMENT,
                summary="no safe fix",
            ),
        )
    end_events = _captured_events(layer)
    assert len(end_events) == 1
    assert end_events[0]["data"]["event"] == "state_changed"
    assert end_events[0]["data"]["state"] == "no_improvement"


def test_variations_step_and_graded_once_dispatched_emit_events(
    source_run, django_capture_on_commit_callbacks
):
    from simulate.models import CallExecution

    fix_run = _fix_run(
        source_run,
        state=AgentFixRun.State.RUNNING,
        step="",
    )
    fix_run.suite_version = None
    fix_run.request = {**fix_run.request, "variations_pending": True}
    fix_run.save(update_fields=["suite_version", "request"])
    layer = MagicMock(group_send=AsyncMock())

    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        patch.object(
            variations, "_write", return_value=variations.VariationsStep.WRITING
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        variations._advance(str(fix_run.id))

    events = _captured_events(layer)
    assert len(events) == 1
    assert events[0]["data"]["event"] == "stage_changed"
    assert events[0]["data"]["step"] == "variations"

    # Winner grading dispatched callback emits eval_grading_updated
    check_run = _run(source_run.environment, key="graded-check", fix_run=fix_run)
    call_exec = CallExecution.objects.filter(
        test_execution_id=check_run.test_execution_id
    ).first()
    assert call_exec is not None
    call_exec.eval_outputs = {"cfg-1": {"status": "pending"}}
    call_exec.save(update_fields=["eval_outputs"])
    layer.group_send.reset_mock()

    with patch(
        "simulate.utils.websocket_notifications.get_channel_layer", return_value=layer
    ):
        engine._graded_once_dispatched(check_run.id, ["cfg-1"], fix_run_id=fix_run.id)()
    grade_events = _captured_events(layer)
    assert len(grade_events) == 1
    assert grade_events[0]["data"]["event"] == "eval_grading_updated"


def test_issue_job_ending_emits_issue_epoch_update(
    environment, user, django_capture_on_commit_callbacks
):
    from model_hub.models.ai_model import AIModel
    from tracer.models.project import Project

    project = Project.objects.create(
        name="Issue WS test",
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    evidence_import = EvidenceImport.no_workspace_objects.create(
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        environment=environment,
        project=project,
        source_kind=EvidenceImport.SourceKind.TRACE,
        created_by=user,
    )
    job = AgentFixIssueJob.no_workspace_objects.create(
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        environment=environment,
        evidence_import=evidence_import,
        sample=[],
        created_by=user,
    )
    layer = MagicMock(group_send=AsyncMock())
    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        issue_jobs._end(job.id, IssueJobEnding(code="stopped", message="Stopped"))

    events = _captured_events(layer)
    assert len(events) == 1
    assert events[0]["type"] == "issue_epoch_update"
    assert events[0]["data"]["job_id"] == str(job.id)
    assert events[0]["data"]["environment_id"] == str(environment.id)


def test_add_candidate_verify_and_draft_and_executor_emit_ws_events(
    environment, source_run, user, storage, django_capture_on_commit_callbacks
):
    from model_hub.models.ai_model import AIModel
    from simulate.pydantic_schemas.agent_fix import FixRequest
    from simulate.services import agent_fix_verify as verify
    from simulate.services import evidence_drafts
    from simulate.services.test_executor import TestExecutor
    from simulate.tests.test_agent_fix_services import _candidate, _receipts
    from simulate.tests.test_agent_fix_verify import _add_candidate_version
    from tracer.models.project import Project

    # 1. add_candidate emits stage_changed
    running_fix = _fix_run(source_run, state=AgentFixRun.State.RUNNING)
    layer = MagicMock(group_send=AsyncMock())
    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        django_capture_on_commit_callbacks(execute=True),
    ):
        _candidate(running_fix, attempt=1)
    cand_events = _captured_events(layer)
    assert [e["data"]["event"] for e in cand_events] == ["stage_changed"]
    assert cand_events[0]["data"]["fix_run_id"] == str(running_fix.id)
    close_fix_run(running_fix.id, AgentFixRun.State.STOPPED)

    # 2. verify.start_verify_change + _score_and_finish emit created + state_changed
    layer.group_send.reset_mock()
    _receipts(source_run, {k: {"refunded": False} for k in KEYS})
    v2 = _add_candidate_version(environment)
    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        patch.object(verify, "start_agent_fix_verify_workflow"),
        patch.object(verify, "start_hosted_harness_gateway_workflow"),
        patch.object(verify, "require_harness_call_usage"),
        django_capture_on_commit_callbacks(execute=True),
    ):
        verify_fix = verify.start_verify_change(
            source_run, agent_version_id=v2.id, user=user
        )
        cand_run = _run(
            environment,
            key="verify-cand",
            fix_run=verify_fix,
        )
        _receipts(cand_run, {k: {"refunded": True} for k in KEYS})
        verify._score_and_finish(
            verify_fix,
            source_run,
            cand_run,
            FixRequest.model_validate(verify_fix.request),
        )
    verify_events = _captured_events(layer)
    assert [e["data"]["event"] for e in verify_events] == ["created", "state_changed"]
    assert verify_events[1]["data"]["state"] == "ready"

    # 3. evidence_drafts._next_batch when drafting finishes emits issue_epoch_update
    project = Project.objects.create(
        name="Draft WS test",
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    evidence_import = EvidenceImport.no_workspace_objects.create(
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        environment=environment,
        project=project,
        source_kind=EvidenceImport.SourceKind.TRACE,
        created_by=user,
    )
    job = AgentFixIssueJob.no_workspace_objects.create(
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        environment=environment,
        evidence_import=evidence_import,
        sample=[],
        created_by=user,
    )
    layer.group_send.reset_mock()
    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        patch.object(evidence_drafts, "start_next_batch", return_value=None),
        patch("simulate.services.evidence_reproduce.maybe_start_reproduce"),
    ):
        evidence_drafts._next_batch(str(evidence_import.id), settled=False)
    draft_events = _captured_events(layer)
    assert len(draft_events) == 1
    assert draft_events[0]["type"] == "issue_epoch_update"
    assert draft_events[0]["data"]["job_id"] == str(job.id)

    # 4. TestExecutor._after_run_completed emits eval_grading_updated & issue_epoch_update
    graded_run = _run(environment, key="graded-winner")
    HostedHarnessJob.no_workspace_objects.filter(id=graded_run.id).update(
        graded_for=verify_fix, graded_at=verify_fix.created_at
    )
    baseline_run = _run(environment, key="issue-baseline")
    job.baseline_run = baseline_run
    job.save(update_fields=["baseline_run", "updated_at"])

    layer.group_send.reset_mock()
    with (
        patch(
            "simulate.utils.websocket_notifications.get_channel_layer",
            return_value=layer,
        ),
        patch("simulate.utils.websocket_notifications.notify_simulation_update"),
    ):
        executor = TestExecutor()
        executor._after_run_completed(str(graded_run.test_execution_id))
        executor._after_run_completed(str(baseline_run.test_execution_id))
    exec_events = _captured_events(layer)
    assert exec_events[0]["type"] == "epoch_update"
    assert exec_events[0]["data"]["event"] == "eval_grading_updated"
    assert exec_events[0]["data"]["fix_run_id"] == str(verify_fix.id)
    assert exec_events[1]["type"] == "issue_epoch_update"
    assert exec_events[1]["data"]["job_id"] == str(job.id)
