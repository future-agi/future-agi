from tfc.temporal.common.registry import TEMPORAL_ACTIVITY_MODULES
from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY
from tfc.temporal.schedules import ALL_SCHEDULES


def test_managed_credit_schedules_registered():
    assert "tfc.temporal.schedules.agentcc_managed" in TEMPORAL_ACTIVITY_MODULES
    for schedule_id, activity_name, interval in (
        ("agentcc-managed-settlement-drain", "drain_managed_settlements_activity", 30),
        ("agentcc-managed-push-sweep", "sweep_unacked_pushes_activity", 60),
    ):
        (schedule,) = [s for s in ALL_SCHEDULES if s.schedule_id == schedule_id]
        assert schedule.activity_name == activity_name
        assert schedule.interval_seconds == interval
        assert _ACTIVITY_REGISTRY[activity_name]["queue"] == schedule.queue == "default"
