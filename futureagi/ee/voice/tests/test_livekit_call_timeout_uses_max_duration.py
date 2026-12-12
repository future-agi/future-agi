"""LiveKit wait and bridge timeouts follow the configured max call duration."""

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from ee.voice.temporal.workflows import call_execution_workflow as wf


class TestMaxCallSeconds:
    def test_defaults_to_35_minutes(self):
        assert wf._max_call_seconds(None) == 2100
        assert wf._max_call_seconds({}) == 2100

    def test_uses_voice_settings(self):
        settings = {"max_call_duration_in_minutes": 60}
        assert wf._max_call_seconds(settings) == 3600


class TestLivekitWaitSeconds:
    def test_hour_long_call_is_not_cut_at_35_minutes(self):
        seconds = wf._max_call_seconds({"max_call_duration_in_minutes": 60})
        wait = wf._livekit_wait_seconds(14400, seconds)
        assert wait >= 3600
        # call_ended at t=40 min arrives before the wait expires
        assert wait > 40 * 60

    def test_max_setting_fits_under_crash_cap(self):
        seconds = wf._max_call_seconds({"max_call_duration_in_minutes": 180})
        wait = wf._livekit_wait_seconds(14400, seconds)
        assert wait == 180 * 60 + wf._CALL_DURATION_MARGIN_SECONDS

    def test_cap_bounds_the_wait(self):
        assert wf._livekit_wait_seconds(1800, 10800) == 1800

    def test_short_calls_keep_the_old_floor(self):
        assert wf._livekit_wait_seconds(14400, 600) == 2100


class TestBridgeTimeout:
    def test_covers_configured_duration(self):
        timeout = wf._bridge_timeout(3600)
        assert timeout >= timedelta(minutes=60)

    def test_short_calls_keep_40_minutes(self):
        assert wf._bridge_timeout(600) == timedelta(minutes=40)


async def _run_livekit_call(patch_enabled, max_minutes):
    """Run the workflow with a LiveKit bridge call and capture the timeouts."""
    responses = {
        "check_call_balance": wf.CheckBalanceOutput(sufficient=True),
        "prepare_call": wf.PrepareCallOutput(
            is_outbound=False,
            provider="livekit",
            voice_settings={"max_call_duration_in_minutes": max_minutes},
        ),
        "initiate_call": {
            "success": True,
            "provider_call_id": "lk-call",
            "provider_data": {"bridge_type": "livekit_bridge"},
        },
    }

    async def execute(name, *args, **kwargs):
        return responses.get(name)

    waits = []

    async def wait_condition(predicate, timeout=None):
        if timeout is None:
            return None
        # Only the call_ended wait passes a timeout; expire it so the run ends.
        waits.append(timeout)
        raise TimeoutError

    def patched(name):
        return patch_enabled if name == wf._LIVEKIT_MAX_DURATION_PATCH else True

    with patch.object(wf, "workflow") as runtime:
        runtime.patched.side_effect = patched
        runtime.info.return_value.workflow_id = "workflow"
        runtime.execute_activity = AsyncMock(side_effect=execute)
        runtime.wait_condition = AsyncMock(side_effect=wait_condition)
        runtime.start_activity = MagicMock()
        await wf.CallExecutionWorkflow().run(
            wf.CallExecutionInput(
                call_id="call",
                org_id="org",
                workspace_id="workspace",
                test_workflow_id="parent",
                test_execution_id="test-execution",
            )
        )

    runtime.start_activity.assert_called_once()
    return waits, runtime.start_activity.call_args


class TestRunWiresTimeouts:
    async def test_patched_run_follows_configured_duration(self):
        waits, call = await _run_livekit_call(True, 60)

        assert waits == [timedelta(seconds=3900)]
        assert call.args[0] == "run_bridge"
        assert call.args[1].max_duration_seconds == 3600
        assert call.kwargs["start_to_close_timeout"] >= timedelta(minutes=60)

    async def test_unpatched_run_keeps_old_timeouts(self):
        waits, call = await _run_livekit_call(False, 60)

        assert waits == [timedelta(seconds=2100)]
        assert call.args[0] == "run_bridge"
        assert call.args[1].max_duration_seconds == 3600
        assert call.kwargs["start_to_close_timeout"] == timedelta(minutes=40)
