"""Tests for scheduled Live View event retention pruning."""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection, transaction
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from simulate.constants.live_view import AlkV14EventType
from simulate.models import (
    AgentDefinition,
    CallExecution,
    HostedHarnessAttempt,
    HostedHarnessEvent,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    RunTest,
    Scenarios,
)
from simulate.models import (
    TestExecution as SimulationTestExecution,
)
from simulate.services.hosted_harness_ingestion import canonical_digest
from simulate.services.live_view_retention import (
    count_expired_live_view_turns,
    prune_old_live_view_events_rows,
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _deletion_is_turned_on(settings):
    """What goes then. Off, the rows are only counted."""
    settings.RETENTION_DELETES_DATA = True


def _create_job_with_attempt(
    organization,
    workspace,
    *,
    state: str,
    terminal_at=None,
    updated_at=None,
    attempt_number: int = 1,
) -> tuple[HostedHarnessJob, HostedHarnessAttempt]:
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=f"ret-{uuid.uuid4().hex}",
        request_digest=f"sha256:{uuid.uuid4().hex * 2}",
        schema_version="futureagi.harness-job.v1",
        payload={"schema_version": "futureagi.harness-job.v1"},
        state=state,
        current_attempt_number=attempt_number,
        seed=1,
        scenario_count=1,
        artifact_level="full",
        max_artifact_bytes=1024,
        terminal_at=terminal_at,
        deadline_at=timezone.now() + timedelta(hours=1),
    )
    if updated_at is not None:
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            updated_at=updated_at
        )
        job.refresh_from_db()
    attempt = _add_attempt(job, attempt_number=attempt_number)
    return job, attempt


def _add_attempt(
    job: HostedHarnessJob,
    *,
    attempt_number: int,
) -> HostedHarnessAttempt:
    return HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=attempt_number,
        state=HostedHarnessAttempt.State.COMPLETED,
        token_hash=uuid.uuid4().hex * 2,
        fence_hash=uuid.uuid4().hex * 2,
        expires_at=timezone.now() + timedelta(hours=1),
    )


def _create_receipt(
    job: HostedHarnessJob,
    attempt: HostedHarnessAttempt,
    *,
    scenario_key: str,
    execution_key: str | None = None,
    trial_index: int = 1,
) -> HostedHarnessReceipt:
    scenario, _ = HostedHarnessScenario.no_workspace_objects.get_or_create(
        job=job,
        scenario_key=scenario_key,
    )
    harness_execution: HostedHarnessExecution | None = None
    if execution_key is not None:
        agent_definition = AgentDefinition.objects.create(
            agent_name=f"ret-agent-{uuid.uuid4().hex[:8]}",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            organization=job.organization,
            workspace=job.workspace,
        )
        run_test = RunTest.no_workspace_objects.create(
            name=f"ret-run-{uuid.uuid4().hex[:8]}",
            organization=job.organization,
            workspace=job.workspace,
            agent_definition=agent_definition,
        )
        test_execution = SimulationTestExecution.no_workspace_objects.create(
            run_test=run_test,
        )
        sim_scenario = Scenarios.no_workspace_objects.create(
            organization=job.organization,
            workspace=job.workspace,
            name=f"Retention scenario {scenario_key}",
            source="synthetic",
        )
        call_execution = CallExecution.no_workspace_objects.create(
            test_execution=test_execution,
            scenario=sim_scenario,
        )
        harness_execution = HostedHarnessExecution.no_workspace_objects.create(
            job=job,
            source_scenario=scenario,
            execution_key=execution_key,
            trial_index=trial_index,
            call_execution=call_execution,
        )
    return HostedHarnessReceipt.no_workspace_objects.create(
        job=job,
        attempt=attempt,
        scenario=scenario,
        execution=harness_execution,
        attempt_number=attempt.attempt_number,
        digest=f"sha256:{uuid.uuid4().hex * 2}",
        status="completed",
        body={"call": {"turns": 2}},
    )


def _create_event(
    attempt: HostedHarnessAttempt,
    *,
    sequence: int,
    event_type: str,
    live_seq: int | None = None,
    scenario_key: str = "s1",
    created_at=None,
) -> HostedHarnessEvent:
    payload = (
        {"active": [], "queued": 0}
        if event_type == AlkV14EventType.HEARTBEAT
        else {"scenario_key": scenario_key}
    )
    event = HostedHarnessEvent.no_workspace_objects.create(
        event_id=f"evt-{uuid.uuid4().hex}",
        attempt=attempt,
        sequence=sequence,
        live_seq=live_seq,
        stage="running",
        event_type=event_type,
        payload=payload,
        digest=canonical_digest(payload),
        emitted_at=timezone.now(),
        accepted=True,
    )
    target_created_at = created_at
    if target_created_at is None:
        job_timestamp = attempt.job.terminal_at or attempt.job.updated_at
        if job_timestamp is not None and job_timestamp < event.created_at:
            target_created_at = job_timestamp
    if target_created_at is not None:
        HostedHarnessEvent.no_workspace_objects.filter(pk=event.pk).update(
            created_at=target_created_at
        )
        event.refresh_from_db()
    return event


def test_prune_old_live_view_events_preserves_unreceipted_turns_and_prunes_heartbeats_and_receipted_turns(
    organization, workspace
):
    now = timezone.now()
    aged_cutoff = now - timedelta(days=20)
    recent_time = now - timedelta(days=3)

    aged_completed_job, aged_terminal_attempt = _create_job_with_attempt(
        organization,
        workspace,
        state=HostedHarnessJob.State.COMPLETED,
        terminal_at=aged_cutoff,
    )
    _create_receipt(
        aged_completed_job,
        aged_terminal_attempt,
        scenario_key="s-legacy-receipted",
    )
    _create_receipt(
        aged_completed_job,
        aged_terminal_attempt,
        scenario_key="s-multi",
        execution_key="s-multi#trial-1",
        trial_index=1,
    )

    _, aged_canceled_attempt = _create_job_with_attempt(
        organization,
        workspace,
        state=HostedHarnessJob.State.CANCELED,
        terminal_at=aged_cutoff,
    )
    _, aged_failed_null_terminal_attempt = _create_job_with_attempt(
        organization,
        workspace,
        state=HostedHarnessJob.State.FAILED,
        terminal_at=None,
        updated_at=aged_cutoff,
    )
    resumed_job, resumed_attempt_1 = _create_job_with_attempt(
        organization,
        workspace,
        state=HostedHarnessJob.State.CANCELED,
        terminal_at=aged_cutoff,
        attempt_number=1,
    )
    _create_receipt(
        resumed_job,
        resumed_attempt_1,
        scenario_key="s-resumed",
    )
    resumed_job.current_attempt_number = 2
    resumed_job.save(update_fields=["current_attempt_number"])
    resumed_attempt_2 = _add_attempt(resumed_job, attempt_number=2)

    recent_job, recent_terminal_attempt = _create_job_with_attempt(
        organization,
        workspace,
        state=HostedHarnessJob.State.COMPLETED,
        terminal_at=recent_time,
    )
    _create_receipt(recent_job, recent_terminal_attempt, scenario_key="s-recent")
    _, active_running_attempt = _create_job_with_attempt(
        organization,
        workspace,
        state=HostedHarnessJob.State.RUNNING,
        terminal_at=None,
        updated_at=aged_cutoff,
    )

    # Aged completed job: heartbeat + receipt-backed scenario_turns MUST be pruned;
    # unreceipted trial 2 turn + stage_changed + terminal MUST remain.
    aged_hb = _create_event(
        aged_terminal_attempt,
        sequence=1,
        event_type=AlkV14EventType.HEARTBEAT.value,
        live_seq=1,
    )
    aged_legacy_receipted_turn = _create_event(
        aged_terminal_attempt,
        sequence=2,
        event_type=AlkV14EventType.SCENARIO_TURN.value,
        live_seq=2,
        scenario_key="s-legacy-receipted",
    )
    aged_exec_receipted_turn = _create_event(
        aged_terminal_attempt,
        sequence=3,
        event_type=AlkV14EventType.SCENARIO_TURN.value,
        live_seq=3,
        scenario_key="s-multi#trial-1",
    )
    aged_exec_unreceipted_turn = _create_event(
        aged_terminal_attempt,
        sequence=4,
        event_type=AlkV14EventType.SCENARIO_TURN.value,
        live_seq=4,
        scenario_key="s-multi#trial-2",
    )
    aged_stage = _create_event(
        aged_terminal_attempt,
        sequence=5,
        event_type="stage_changed",
        live_seq=5,
    )
    aged_term = _create_event(
        aged_terminal_attempt,
        sequence=6,
        event_type="terminal",
        live_seq=6,
    )
    # Aged canceled job without receipt: heartbeat pruned, turn preserved.
    canceled_hb = _create_event(
        aged_canceled_attempt,
        sequence=1,
        event_type=AlkV14EventType.HEARTBEAT.value,
        live_seq=1,
    )
    canceled_unreceipted_turn = _create_event(
        aged_canceled_attempt,
        sequence=2,
        event_type=AlkV14EventType.SCENARIO_TURN.value,
        live_seq=2,
        scenario_key="s-canceled",
    )
    # Aged failed job with terminal_at=None falls back to updated_at: heartbeat pruned, turn preserved.
    aged_null_hb = _create_event(
        aged_failed_null_terminal_attempt,
        sequence=1,
        event_type=AlkV14EventType.HEARTBEAT.value,
        live_seq=1,
    )
    failed_unreceipted_turn = _create_event(
        aged_failed_null_terminal_attempt,
        sequence=2,
        event_type=AlkV14EventType.SCENARIO_TURN.value,
        live_seq=2,
        scenario_key="s-failed",
    )
    # Resumed job: attempt 1 receipted turn pruned, attempt 2 unreceipted turn preserved.
    resumed_a1_turn = _create_event(
        resumed_attempt_1,
        sequence=1,
        event_type=AlkV14EventType.SCENARIO_TURN.value,
        live_seq=1,
        scenario_key="s-resumed",
    )
    resumed_a2_unreceipted_turn = _create_event(
        resumed_attempt_2,
        sequence=1,
        event_type=AlkV14EventType.SCENARIO_TURN.value,
        live_seq=2,
        scenario_key="s-resumed",
    )
    # Recent terminal job: must be retained even with receipt.
    recent_hb = _create_event(
        recent_terminal_attempt,
        sequence=1,
        event_type=AlkV14EventType.HEARTBEAT.value,
        live_seq=1,
    )
    recent_turn = _create_event(
        recent_terminal_attempt,
        sequence=2,
        event_type=AlkV14EventType.SCENARIO_TURN.value,
        live_seq=2,
        scenario_key="s-recent",
    )
    # Active running job: must be retained even if old.
    active_hb = _create_event(
        active_running_attempt,
        sequence=1,
        event_type=AlkV14EventType.HEARTBEAT.value,
        live_seq=1,
    )

    # Not turned on: heartbeats go, the turns are counted.
    turns = HostedHarnessEvent.no_workspace_objects.filter(
        event_type=AlkV14EventType.SCENARIO_TURN.value
    )
    turns_before = turns.count()
    with (
        transaction.atomic(),
        override_settings(RETENTION_DELETES_DATA=None),
        patch("simulate.services.live_view_retention.logger") as logger,
    ):
        heartbeats = prune_old_live_view_events_rows(now=now)["deleted"]
        assert heartbeats > 0
        assert turns.count() == turns_before
        transaction.set_rollback(True)
    waiting = logger.info.call_args_list[0].kwargs
    assert (waiting["data"], waiting["rows"]) == ("live_view_turns", 6 - heartbeats)
    reported = count_expired_live_view_turns(now=now)
    assert (reported.data, reported.days) == ("live_view_turns", 14)
    assert reported.rows == 6 - heartbeats
    assert reported.oldest is not None and reported.oldest < now - timedelta(days=14)

    with override_settings(LIVE_VIEW_EVENT_RETENTION_DAYS=14):
        summary = prune_old_live_view_events_rows(batch_size=2, now=now)

    assert summary == {"deleted": 6, "batches": 3, "retention_days": 14}
    remaining_ids = set(
        HostedHarnessEvent.no_workspace_objects.values_list("event_id", flat=True)
    )
    for deleted_event in (
        aged_hb,
        aged_legacy_receipted_turn,
        aged_exec_receipted_turn,
        canceled_hb,
        aged_null_hb,
        resumed_a1_turn,
    ):
        assert deleted_event.event_id not in remaining_ids

    assert {
        aged_exec_unreceipted_turn.event_id,
        aged_stage.event_id,
        aged_term.event_id,
        canceled_unreceipted_turn.event_id,
        failed_unreceipted_turn.event_id,
        resumed_a2_unreceipted_turn.event_id,
        recent_hb.event_id,
        recent_turn.event_id,
        active_hb.event_id,
    } <= remaining_ids


def test_prune_old_live_view_events_exceeds_twenty_batches_and_respects_time_budget(
    organization, workspace
):
    now = timezone.now()
    aged_cutoff = now - timedelta(days=20)
    _, aged_attempt = _create_job_with_attempt(
        organization,
        workspace,
        state=HostedHarnessJob.State.COMPLETED,
        terminal_at=aged_cutoff,
    )

    unbounded_events = [
        _create_event(
            aged_attempt,
            sequence=seq,
            event_type=AlkV14EventType.HEARTBEAT.value,
            live_seq=seq,
        )
        for seq in range(1, 26)
    ]

    with override_settings(LIVE_VIEW_EVENT_RETENTION_DAYS=14):
        summary = prune_old_live_view_events_rows(batch_size=1, now=now)

    assert summary == {"deleted": 25, "batches": 25, "retention_days": 14}
    assert not HostedHarnessEvent.no_workspace_objects.filter(
        event_id__in=[event.event_id for event in unbounded_events]
    ).exists()

    budget_events = [
        _create_event(
            aged_attempt,
            sequence=100 + seq,
            event_type=AlkV14EventType.HEARTBEAT.value,
            live_seq=100 + seq,
        )
        for seq in range(1, 11)
    ]
    clock_samples = iter([0.0, 4.0, 10.5, 10.5])

    with override_settings(LIVE_VIEW_EVENT_RETENTION_DAYS=14):
        budget_summary = prune_old_live_view_events_rows(
            batch_size=2,
            max_seconds=10.0,
            now=now,
            monotonic=lambda: next(clock_samples),
        )

    assert budget_summary == {"deleted": 4, "batches": 2, "retention_days": 14}
    assert (
        HostedHarnessEvent.no_workspace_objects.filter(
            event_id__in=[event.event_id for event in budget_events]
        ).count()
        == 6
    )


def test_live_view_event_retention_task_is_registered_in_temporal_schedules_and_worker():
    from simulate.tasks.live_view_retention import prune_old_live_view_events
    from tfc.temporal.common import registry
    from tfc.temporal.drop_in.decorator import _ACTIVITY_WRAPPERS
    from tfc.temporal.schedules import ALL_SCHEDULES

    (config,) = [
        schedule
        for schedule in ALL_SCHEDULES
        if schedule.schedule_id == "prune-old-live-view-events"
    ]
    assert (config.activity_name, config.interval_seconds, config.queue) == (
        prune_old_live_view_events._activity_name,
        86400,
        "default",
    )
    assert prune_old_live_view_events._metadata["max_retries"] == 0
    assert "simulate.tasks.live_view_retention" in registry.TEMPORAL_ACTIVITY_MODULES
    activities = registry.get_activities_for_queue("default")
    assert _ACTIVITY_WRAPPERS["prune_old_live_view_events"] in activities

    with patch(
        "simulate.services.live_view_retention.prune_old_live_view_events_rows",
        return_value={"deleted": 5, "batches": 1, "retention_days": 14},
    ) as prune_mock:
        result = prune_old_live_view_events._original_func()
    assert result == {"deleted": 5, "batches": 1, "retention_days": 14}
    prune_mock.assert_called_once_with()


def test_prune_old_live_view_events_keyset_query_uses_created_at_index_bounds(
    organization, workspace
):
    now = timezone.now()
    aged_cutoff = now - timedelta(days=20)
    _, aged_attempt = _create_job_with_attempt(
        organization,
        workspace,
        state=HostedHarnessJob.State.COMPLETED,
        terminal_at=aged_cutoff,
    )
    # Four aged events eligible for pruning across two keyset batches (batch_size=2).
    aged_events = [
        _create_event(
            aged_attempt,
            sequence=seq,
            event_type=AlkV14EventType.HEARTBEAT.value,
            live_seq=seq,
            created_at=aged_cutoff + timedelta(seconds=seq),
        )
        for seq in range(1, 5)
    ]
    # An event whose own created_at is newer than the retention cutoff must stay out of scope.
    recent_created_event = _create_event(
        aged_attempt,
        sequence=99,
        event_type=AlkV14EventType.HEARTBEAT.value,
        live_seq=99,
        created_at=now - timedelta(days=1),
    )

    with (
        override_settings(LIVE_VIEW_EVENT_RETENTION_DAYS=14),
        CaptureQueriesContext(connection) as captured,
    ):
        summary = prune_old_live_view_events_rows(batch_size=2, now=now)

    assert summary == {"deleted": 4, "batches": 2, "retention_days": 14}
    assert not HostedHarnessEvent.no_workspace_objects.filter(
        event_id__in=[event.event_id for event in aged_events]
    ).exists()
    assert HostedHarnessEvent.no_workspace_objects.filter(
        event_id=recent_created_event.event_id
    ).exists()

    batch_select_sqls = [
        query["sql"]
        for query in captured
        if query["sql"].lstrip().upper().startswith("SELECT")
        and "simulate_hosted_harness_event" in query["sql"]
    ]
    assert len(batch_select_sqls) >= 2
    assert '"simulate_hosted_harness_event"."created_at" <' in batch_select_sqls[0]
    assert '"simulate_hosted_harness_event"."created_at" <' in batch_select_sqls[1]
    assert '"simulate_hosted_harness_event"."created_at" >=' in batch_select_sqls[1]
