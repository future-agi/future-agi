"""Tests for scheduled Live View event retention pruning."""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import override_settings
from django.utils import timezone

from simulate.constants.live_view import AlkV14EventType
from simulate.models import (
    HostedHarnessAttempt,
    HostedHarnessEvent,
    HostedHarnessJob,
)
from simulate.services.hosted_harness_ingestion import canonical_digest
from simulate.services.live_view_retention import prune_old_live_view_events_rows

pytestmark = pytest.mark.django_db


def _create_job_with_attempt(
    organization,
    workspace,
    *,
    state: str,
    terminal_at=None,
    updated_at=None,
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
        current_attempt_number=1,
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
    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=1,
        state=HostedHarnessAttempt.State.COMPLETED,
        token_hash=uuid.uuid4().hex * 2,
        fence_hash=uuid.uuid4().hex * 2,
        expires_at=timezone.now() + timedelta(hours=1),
    )
    return job, attempt


def _create_event(
    attempt: HostedHarnessAttempt,
    *,
    sequence: int,
    event_type: str,
    live_seq: int | None = None,
) -> HostedHarnessEvent:
    payload = (
        {"active": [], "queued": 0}
        if event_type == AlkV14EventType.HEARTBEAT
        else {"scenario_key": "s1"}
    )
    return HostedHarnessEvent.no_workspace_objects.create(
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


def test_prune_old_live_view_events_deletes_only_aged_terminal_heartbeat_and_turn_rows(
    organization, workspace
):
    now = timezone.now()
    aged_cutoff = now - timedelta(days=20)
    recent_time = now - timedelta(days=3)

    _, aged_terminal_attempt = _create_job_with_attempt(
        organization,
        workspace,
        state=HostedHarnessJob.State.COMPLETED,
        terminal_at=aged_cutoff,
    )
    _, aged_failed_null_terminal_attempt = _create_job_with_attempt(
        organization,
        workspace,
        state=HostedHarnessJob.State.FAILED,
        terminal_at=None,
        updated_at=aged_cutoff,
    )
    _, recent_terminal_attempt = _create_job_with_attempt(
        organization,
        workspace,
        state=HostedHarnessJob.State.COMPLETED,
        terminal_at=recent_time,
    )
    _, active_running_attempt = _create_job_with_attempt(
        organization,
        workspace,
        state=HostedHarnessJob.State.RUNNING,
        terminal_at=None,
        updated_at=aged_cutoff,
    )

    # Aged terminal job: heartbeat + scenario_turn MUST be pruned; stage_changed + terminal MUST remain.
    aged_hb = _create_event(
        aged_terminal_attempt,
        sequence=1,
        event_type=AlkV14EventType.HEARTBEAT.value,
        live_seq=1,
    )
    aged_turn = _create_event(
        aged_terminal_attempt,
        sequence=2,
        event_type=AlkV14EventType.SCENARIO_TURN.value,
        live_seq=2,
    )
    aged_stage = _create_event(
        aged_terminal_attempt,
        sequence=3,
        event_type="stage_changed",
        live_seq=3,
    )
    aged_term = _create_event(
        aged_terminal_attempt,
        sequence=4,
        event_type="terminal",
        live_seq=4,
    )
    # Aged failed job with terminal_at=None falls back to updated_at.
    aged_null_hb = _create_event(
        aged_failed_null_terminal_attempt,
        sequence=1,
        event_type=AlkV14EventType.HEARTBEAT.value,
        live_seq=1,
    )
    # Recent terminal job: must be retained.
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
    )
    # Active running job: must be retained even if old.
    active_hb = _create_event(
        active_running_attempt,
        sequence=1,
        event_type=AlkV14EventType.HEARTBEAT.value,
        live_seq=1,
    )

    with override_settings(LIVE_VIEW_EVENT_RETENTION_DAYS=14):
        summary = prune_old_live_view_events_rows(batch_size=2, now=now)

    assert summary == {"deleted": 3, "batches": 2, "retention_days": 14}
    remaining_ids = set(
        HostedHarnessEvent.no_workspace_objects.values_list("event_id", flat=True)
    )
    assert aged_hb.event_id not in remaining_ids
    assert aged_turn.event_id not in remaining_ids
    assert aged_null_hb.event_id not in remaining_ids
    assert {
        aged_stage.event_id,
        aged_term.event_id,
        recent_hb.event_id,
        recent_turn.event_id,
        active_hb.event_id,
    } <= remaining_ids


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
