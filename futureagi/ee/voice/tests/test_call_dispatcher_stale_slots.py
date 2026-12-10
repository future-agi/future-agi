"""The call dispatcher must not reap slots of calls still inside their duration."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from ee.voice.temporal.workflows import call_dispatcher_workflow as wf
from simulate.temporal.types.dispatcher import ActiveCall

NOW = datetime(2026, 2, 12, 12, 0, 0, tzinfo=timezone.utc)


def _dispatcher_with_slot(age: timedelta):
    dispatcher = wf.CallDispatcherWorkflow()
    dispatcher._state.active_calls["call"] = ActiveCall(
        call_id="call",
        org_id="org",
        granted_at=(NOW - age).isoformat(),
    )
    dispatcher._state.org_call_counts["org"] = 1
    return dispatcher


def _reap(dispatcher, patched: bool):
    with patch.object(wf, "workflow") as runtime:
        runtime.now.return_value = NOW
        runtime.patched.return_value = patched
        runtime.logger = MagicMock()
        dispatcher._reap_stale_slots()


class TestReapStaleSlots:
    def test_three_hour_call_keeps_its_slot(self):
        dispatcher = _dispatcher_with_slot(timedelta(minutes=185))

        _reap(dispatcher, patched=True)

        assert "call" in dispatcher._state.active_calls
        assert dispatcher._state.total_released == 0

    def test_slot_past_the_long_threshold_is_reaped(self):
        age = timedelta(seconds=wf.LONG_CALL_STALE_SLOT_THRESHOLD_SECONDS + 60)
        dispatcher = _dispatcher_with_slot(age)

        _reap(dispatcher, patched=True)

        assert "call" not in dispatcher._state.active_calls
        assert dispatcher._state.total_released == 1

    def test_replay_keeps_the_old_40_minute_limit(self):
        dispatcher = _dispatcher_with_slot(timedelta(minutes=50))

        _reap(dispatcher, patched=False)

        assert "call" not in dispatcher._state.active_calls
