"""Exercise the server visibility memo, not a mocked describe response."""

import os
from uuid import uuid4

import pytest
from temporalio.client import Client

from tfc.temporal.schedules.config import ScheduleConfig
from tfc.temporal.schedules.manager import _build_schedule_for_config, _listed_schedule


@pytest.mark.skipif(
    not os.environ.get("TEMPORAL_TEST_ADDRESS"),
    reason="requires a disposable Temporal service",
)
@pytest.mark.asyncio
async def test_temporal_listing_preserves_operator_state_and_timezone():
    client = await Client.connect(os.environ["TEMPORAL_TEST_ADDRESS"])
    schedule_id = f"visibility-test-{uuid4()}"
    note = "paused by operator for maintenance"
    schedule = _build_schedule_for_config(
        ScheduleConfig(
            schedule_id=schedule_id,
            activity_name="visibility-fixture",
            interval_seconds=300,
            paused=True,
            description=note,
        )
    )
    schedule.spec.time_zone_name = "Asia/Kolkata"
    handle = await client.create_schedule(schedule_id, schedule)
    try:
        listed = await _listed_schedule(client, schedule_id)
        assert listed is not None
        assert listed.state.paused is True
        assert listed.state.note == note
        assert listed.spec.time_zone_name == "Asia/Kolkata"
    finally:
        await handle.delete()
