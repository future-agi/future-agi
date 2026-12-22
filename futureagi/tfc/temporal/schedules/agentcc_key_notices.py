"""Schedule for versioned AgentCC gateway API key notices."""

from temporalio.client import ScheduleOverlapPolicy

from tfc.temporal.drop_in import temporal_activity
from tfc.temporal.schedules.config import ScheduleConfig

GATEWAY_KEY_NOTICES_SCHEDULE_ID = "agentcc-gateway-key-notices"


@temporal_activity(max_retries=0, time_limit=120, queue="default")
def sweep_gateway_key_notices_activity():
    """Send the gateway every API key change it has not confirmed (see
    agentcc.services.key_notices). The next tick is the retry."""
    from agentcc.services.key_notices import sweep_gateway_key_notices

    return sweep_gateway_key_notices()


AGENTCC_KEY_NOTICE_SCHEDULES: list[ScheduleConfig] = [
    ScheduleConfig(
        schedule_id=GATEWAY_KEY_NOTICES_SCHEDULE_ID,
        activity_name="sweep_gateway_key_notices_activity",
        interval_seconds=30,
        queue="default",
        # One sweep at a time.
        overlap_policy=ScheduleOverlapPolicy.SKIP,
        description="Send the gateway every API key change it has not confirmed",
    ),
]
