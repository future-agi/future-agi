"""Temporal schedules for the AgentCC gateway."""

from temporalio.client import ScheduleOverlapPolicy

from tfc.temporal.schedules.config import ScheduleConfig

GATEWAY_KEY_NOTICES_SCHEDULE_ID = "agentcc-gateway-key-notices"

AGENTCC_SCHEDULES = [
    ScheduleConfig(
        schedule_id=GATEWAY_KEY_NOTICES_SCHEDULE_ID,
        activity_name="sweep_gateway_key_notices",
        interval_seconds=30,
        queue="default",
        # One sweeper run at a time.
        overlap_policy=ScheduleOverlapPolicy.SKIP,
        description="Send the gateway every API key change it has not confirmed",
    ),
]
