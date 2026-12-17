"""
Tests for the schedule manager's contract with the activity registry.

The fix: ``a_register_schedules`` must call ``_import_temporal_activity_modules``
before iterating ScheduleConfig entries, otherwise ``_ACTIVITY_REGISTRY`` is
empty when ``_build_schedule_for_config`` runs and every schedule falls back
to ``DEFAULT_RETRY_POLICY`` regardless of decorator-declared max_retries.
"""

import asyncio
import dataclasses
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.core.cache import cache
from temporalio.client import ScheduleAlreadyRunningError, ScheduleSpec, ScheduleState
from temporalio.service import RPCError, RPCStatusCode

from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY, temporal_activity
from tfc.temporal.drop_in.workflow import TaskRunnerInput
from tfc.temporal.schedules.config import ScheduleConfig
from tfc.temporal.schedules.manager import (
    _build_schedule_for_config,
    _restore_receipt_key,
    a_register_schedules,
    a_update_schedule,
    register_schedules,
)


@pytest.fixture(autouse=True)
def _isolate_registry():
    snapshot = dict(_ACTIVITY_REGISTRY)
    try:
        yield
    finally:
        _ACTIVITY_REGISTRY.clear()
        _ACTIVITY_REGISTRY.update(snapshot)


@pytest.fixture(autouse=True)
def _isolate_restore_receipts():
    ids = ("current-schedule", "new-schedule")
    cache.delete_many([_restore_receipt_key(sid) for sid in ids])
    yield
    cache.delete_many([_restore_receipt_key(sid) for sid in ids])


class TestRegisterSchedulesPopulatesActivityRegistry:
    """Order-of-operations: imports must run BEFORE schedules are built."""

    @pytest.mark.asyncio
    async def test_register_schedules_calls_activity_module_import(self):
        """Confirms the bugfix call site: a_register_schedules invokes
        _import_temporal_activity_modules before iterating configs."""
        client = MagicMock()
        client.list_schedules = AsyncMock(return_value=_AsyncIterMock([]))
        client.get_schedule_handle = MagicMock()
        client.create_schedule = AsyncMock()

        with patch(
            "tfc.temporal.common.registry._import_temporal_activity_modules"
        ) as mock_import:
            await a_register_schedules(client, schedules=[], cleanup_orphans=False)

        mock_import.assert_called_once()


class TestBuildScheduleReadsRegistry:
    """_build_schedule_for_config must thread the activity's
    decorator-declared max_retries / retry_delay onto TaskRunnerInput."""

    def test_known_activity_propagates_retry_metadata(self):
        @temporal_activity(
            name="fixture_scheduled_activity", max_retries=2, retry_delay=15
        )
        def _scheduled_no_op():
            return None

        config = ScheduleConfig(
            schedule_id="fixture-schedule",
            activity_name="fixture_scheduled_activity",
            interval_seconds=300,
            queue="default",
        )

        schedule = _build_schedule_for_config(config)
        run_input = schedule.action.args[0]

        assert isinstance(run_input, TaskRunnerInput)
        assert run_input.max_retries == 2
        assert run_input.retry_delay == 15

    def test_unknown_activity_passes_none(self):
        config = ScheduleConfig(
            schedule_id="fixture-unknown",
            activity_name="never_registered_scheduled_activity",
            interval_seconds=300,
            queue="default",
        )

        schedule = _build_schedule_for_config(config)
        run_input = schedule.action.args[0]

        # No registry entry → both fields stay None; workflow uses DEFAULT_RETRY_POLICY.
        assert run_input.max_retries is None
        assert run_input.retry_delay is None
        assert run_input.time_limit is None
        assert run_input.schedule_to_start_timeout is None

    def test_known_activity_propagates_timeouts(self):
        """A scheduled run must stop at the activity's own limit; without it
        the workflow's 12 h fallback lets one hung pass block every later
        firing under overlap SKIP."""

        @temporal_activity(
            name="fixture_scheduled_timed_activity",
            time_limit=120,
            schedule_to_start_timeout=600,
        )
        def _scheduled_timed_no_op():
            return None

        @temporal_activity(name="fixture_scheduled_default_limit_activity")
        def _scheduled_default_no_op():
            return None

        timed = _build_schedule_for_config(
            ScheduleConfig(
                schedule_id="fixture-timed",
                activity_name="fixture_scheduled_timed_activity",
                interval_seconds=300,
            )
        ).action.args[0]
        default = _build_schedule_for_config(
            ScheduleConfig(
                schedule_id="fixture-default-limit",
                activity_name="fixture_scheduled_default_limit_activity",
                interval_seconds=300,
            )
        ).action.args[0]

        assert timed.time_limit == 120
        assert timed.schedule_to_start_timeout == 600
        # The decorator's own default, not the workflow's 12 h.
        assert default.time_limit == 3600
        assert default.schedule_to_start_timeout is None

    def test_jitter_is_passed_to_temporal_schedule_spec(self):
        config = ScheduleConfig(
            schedule_id="fixture-jitter",
            activity_name="never_registered_scheduled_activity",
            interval_seconds=300,
            jitter_seconds=45,
            queue="default",
        )

        schedule = _build_schedule_for_config(config)

        assert schedule.spec.jitter == timedelta(seconds=45)

    def test_activity_arguments_are_pinned_in_schedule_input(self):
        config = ScheduleConfig(
            schedule_id="fixture-arguments",
            activity_name="never_registered_scheduled_activity",
            interval_seconds=300,
            activity_args=("workspace",),
            activity_kwargs={"mode": "incremental"},
        )

        schedule = _build_schedule_for_config(config)
        run_input = schedule.action.args[0]

        assert run_input.args == ["workspace"]
        assert run_input.kwargs == {"mode": "incremental"}


class TestUpdateSchedule:
    @pytest.mark.asyncio
    async def test_update_preserves_timezone_without_overwriting_new_jitter(self):
        client = MagicMock()
        handle = MagicMock()
        client.get_schedule_handle.return_value = handle

        async def update(updater):
            existing_spec = ScheduleSpec(time_zone_name="America/New_York")
            existing_schedule = MagicMock()
            existing_schedule.spec = existing_spec
            description = MagicMock()
            description.schedule = existing_schedule
            return await updater(MagicMock(description=description))

        handle.update = AsyncMock(side_effect=update)
        schedule = _build_schedule_for_config(
            ScheduleConfig(
                schedule_id="fixture-jitter",
                activity_name="never_registered_scheduled_activity",
                interval_seconds=300,
                jitter_seconds=45,
                queue="default",
            )
        )

        await a_update_schedule(client, "fixture-jitter", schedule)

        assert schedule.spec.time_zone_name == "America/New_York"
        assert schedule.spec.jitter == timedelta(seconds=45)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("keep_state", [True, False])
    async def test_update_keeps_the_existing_state_unless_told_not_to(self, keep_state):
        existing_state = ScheduleState(note="Paused for incident 42", paused=True)
        client = MagicMock()
        handle = MagicMock()
        client.get_schedule_handle.return_value = handle
        sent = {}

        async def update(updater):
            description = SimpleNamespace(
                schedule=SimpleNamespace(spec=ScheduleSpec(), state=existing_state)
            )
            sent["schedule"] = (
                await updater(MagicMock(description=description))
            ).schedule

        handle.update = AsyncMock(side_effect=update)
        schedule = _build_schedule_for_config(
            ScheduleConfig(
                schedule_id="fixture-state",
                activity_name="never_registered_scheduled_activity",
                interval_seconds=300,
            )
        )
        rebuilt_state = schedule.state

        await a_update_schedule(
            client, "fixture-state", schedule, keep_state=keep_state
        )

        expected = existing_state if keep_state else rebuilt_state
        assert sent["schedule"].state == expected


@pytest.fixture
def schedule_inventory(monkeypatch):
    """Fake only Temporal's boundary; registration/cleanup/build/update stay real."""
    retained = {"unified-property-catalog-dev", "operator-kept-schedule"}
    configs = [
        ScheduleConfig(
            schedule_id=schedule_id,
            activity_name="fixture_scheduled_activity",
            interval_seconds=300,
            queue="default",
        )
        for schedule_id in ("current-schedule", "new-schedule")
    ]
    stored = {
        schedule_id: _build_schedule_for_config(
            ScheduleConfig(
                schedule_id=schedule_id,
                activity_name="previous_activity",
                interval_seconds=60,
                queue="default",
            )
        )
        for schedule_id in sorted(retained | {"current-schedule"})
    }
    original = dict(stored)
    handles = {}

    def get_handle(schedule_id):
        if schedule_id not in handles:

            async def describe():
                return SimpleNamespace(
                    schedule=stored[schedule_id],
                    raw_description=SimpleNamespace(conflict_token=b"1"),
                )

            async def update(updater):
                result = await updater(SimpleNamespace(description=await describe()))
                stored[schedule_id] = result.schedule

            async def delete():
                del stored[schedule_id]

            handles[schedule_id] = MagicMock(
                describe=AsyncMock(side_effect=describe),
                update=AsyncMock(side_effect=update),
                delete=AsyncMock(side_effect=delete),
            )
        return handles[schedule_id]

    async def create(schedule_id, schedule, *, trigger_immediately):
        assert schedule_id not in stored
        # Temporal's create_schedule rejects inconsistent action limits.
        assert schedule.state.limited_actions == bool(
            schedule.state.remaining_actions
        ), "limited_actions must match whether there are remaining actions"
        assert trigger_immediately is False
        stored[schedule_id] = schedule

    client = MagicMock()
    client.get_schedule_handle.side_effect = get_handle
    client.list_schedules = AsyncMock(
        side_effect=lambda: _AsyncIterMock(
            [SimpleNamespace(id=schedule_id) for schedule_id in stored]
        )
    )
    client.create_schedule = AsyncMock(side_effect=create)
    monkeypatch.setattr(
        "tfc.temporal.common.registry._import_temporal_activity_modules", MagicMock()
    )
    return client, configs, retained, stored, original, handles


@pytest.mark.parametrize("entrypoint", ["async", "sync"])
@pytest.mark.parametrize("cleanup_orphans", [None, False, True])
def test_registration_preserves_unknown_schedules_unless_cleanup_is_explicit(
    schedule_inventory, entrypoint, cleanup_orphans
):
    client, configs, retained, stored, original, handles = schedule_inventory
    # Omission independently exercises each public function's default.
    options = {} if cleanup_orphans is None else {"cleanup_orphans": cleanup_orphans}
    if entrypoint == "async":
        asyncio.run(a_register_schedules(client, configs, **options))
    else:
        register_schedules(client, configs, **options)

    expected_ids = {"current-schedule", "new-schedule"}
    if cleanup_orphans:
        client.list_schedules.assert_awaited_once_with()
        for schedule_id in retained:
            handles[schedule_id].delete.assert_awaited_once_with()
    else:
        expected_ids |= retained
        client.list_schedules.assert_not_called()
        client.list_schedules.assert_not_awaited()
        for schedule_id in retained:
            assert stored[schedule_id] is original[schedule_id]
            assert schedule_id not in handles
    assert set(stored) == expected_ids
    handles["current-schedule"].update.assert_awaited_once()
    handles["current-schedule"].delete.assert_not_awaited()
    handles["new-schedule"].delete.assert_not_awaited()
    client.create_schedule.assert_awaited_once_with(
        "new-schedule", stored["new-schedule"], trigger_immediately=False
    )
    for schedule_id in ("current-schedule", "new-schedule"):
        assert stored[schedule_id].spec.intervals[0].every == timedelta(seconds=300)
        assert (
            stored[schedule_id].action.args[0].activity_name
            == "fixture_scheduled_activity"
        )


def test_registration_keeps_an_operator_pause_while_syncing_the_definition(
    schedule_inventory,
):
    # Every deploy registers every schedule, so an incident pause must outlive it.
    client, configs, _, stored, _, _ = schedule_inventory
    operator_state = ScheduleState(note="Paused for incident 42", paused=True)
    stored["current-schedule"].state = operator_state

    asyncio.run(a_register_schedules(client, configs))

    current = stored["current-schedule"]
    assert current.state == operator_state
    assert current.spec.intervals[0].every == timedelta(seconds=300)
    assert current.action.args[0].activity_name == "fixture_scheduled_activity"


@pytest.mark.parametrize("paused", [False, True])
def test_new_schedule_is_created_in_its_definition_state(schedule_inventory, paused):
    client, configs, _, stored, _, _ = schedule_inventory
    configs[1] = dataclasses.replace(configs[1], paused=paused)

    asyncio.run(a_register_schedules(client, configs))

    assert stored["new-schedule"].state.paused is paused


def test_definition_pause_is_not_reapplied_to_an_existing_schedule(
    schedule_inventory,
):
    # An operator unpaused a schedule that shipped paused; the next deploy
    # must not pause it again.
    client, configs, _, stored, _, _ = schedule_inventory
    configs[0] = dataclasses.replace(configs[0], paused=True)
    operator_state = ScheduleState(note="Unpaused via management command")
    stored["current-schedule"].state = operator_state

    asyncio.run(a_register_schedules(client, configs))

    assert stored["current-schedule"].state == operator_state


def _failed_workflow_task():
    return RPCError("Workflow Task in failed state", RPCStatusCode.INTERNAL, b"")


def _pause_for_maintenance(schedule):
    schedule.state = ScheduleState(
        paused=True,
        note="paused by operator for maintenance",
        limited_actions=True,
        remaining_actions=7,
    )
    schedule.spec.time_zone_name = "Asia/Kolkata"


def _assert_recreated_with_operator_state(client, handle, config):
    handle.delete.assert_awaited_once_with()
    client.create_schedule.assert_awaited_once()
    schedule_id, schedule = client.create_schedule.await_args.args
    assert schedule_id == config.schedule_id
    assert schedule.state.paused is True
    assert schedule.state.note == "paused by operator for maintenance"
    assert schedule.state.limited_actions is True
    assert schedule.state.remaining_actions == 7
    assert schedule.spec.time_zone_name == "Asia/Kolkata"
    assert schedule.action.args[0].activity_name == config.activity_name


def test_failed_workflow_task_recreate_keeps_operator_pause_note_and_tz_on_create_or_update_path(
    schedule_inventory,
):
    client, (config, _), _, stored, _, _ = schedule_inventory
    _pause_for_maintenance(stored[config.schedule_id])
    handle = client.get_schedule_handle(config.schedule_id)
    handle.update.side_effect = _failed_workflow_task()

    asyncio.run(a_register_schedules(client, [config]))

    _assert_recreated_with_operator_state(client, handle, config)


def test_failed_workflow_task_recreate_keeps_operator_pause_note_and_tz_on_already_running_path(
    schedule_inventory,
):
    client, (config, _), _, stored, _, _ = schedule_inventory
    _pause_for_maintenance(stored[config.schedule_id])
    handle = client.get_schedule_handle(config.schedule_id)
    handle.update.side_effect = _failed_workflow_task()
    with patch(
        "tfc.temporal.schedules.manager.a_create_or_update_schedule",
        side_effect=ScheduleAlreadyRunningError(),
    ):
        asyncio.run(a_register_schedules(client, [config]))

    handle.update.assert_awaited_once()
    _assert_recreated_with_operator_state(client, handle, config)


@pytest.mark.parametrize("live_note", ["temporary action budget", None])
def test_failed_workflow_task_recreate_exhausted_limited_schedule_stays_paused(
    schedule_inventory, live_note
):
    client, (config, _), _, stored, _, _ = schedule_inventory
    live = stored[config.schedule_id]
    live.state = ScheduleState(
        paused=False, note=live_note, limited_actions=True, remaining_actions=0
    )
    live.spec.time_zone_name = "Asia/Kolkata"
    handle = client.get_schedule_handle(config.schedule_id)
    handle.update.side_effect = _failed_workflow_task()

    def before_delete(event, **fields):
        if event == "schedule_failed_workflow_task":
            handle.delete.assert_not_awaited()

    with patch(
        "tfc.temporal.schedules.manager.logger.warning", side_effect=before_delete
    ) as warning:
        asyncio.run(a_register_schedules(client, [config]))

    reason = "paused by schedule registration: its action limit was used up"
    expected_note = f"{live_note} ({reason})" if live_note else reason
    handle.delete.assert_awaited_once_with()
    client.create_schedule.assert_awaited_once()
    schedule_id, created = client.create_schedule.await_args.args
    assert schedule_id == config.schedule_id
    assert stored[schedule_id] is created
    assert created.state.paused is True
    assert created.state.note == expected_note
    assert created.state.limited_actions is False
    assert created.state.remaining_actions == 0
    [fields] = [
        c.kwargs
        for c in warning.call_args_list
        if c.args == ("schedule_failed_workflow_task",)
    ]
    assert fields["schedule_id"] == schedule_id
    assert fields["note"] == expected_note
    assert fields["time_zone_name"] == "Asia/Kolkata"
    assert fields["normalized_exhausted_limit"] is True


def test_failed_workflow_task_recreate_keeps_live_unpaused_over_config_paused(
    schedule_inventory,
):
    client, (config, _), _, stored, _, _ = schedule_inventory
    config = dataclasses.replace(config, paused=True)
    stored[config.schedule_id].state = ScheduleState(paused=False)
    handle = client.get_schedule_handle(config.schedule_id)
    handle.update.side_effect = _failed_workflow_task()

    asyncio.run(a_register_schedules(client, [config]))

    client.create_schedule.assert_awaited_once()
    assert stored[config.schedule_id].state.paused is False


def test_failed_workflow_task_recreate_without_live_schedule_uses_config(
    schedule_inventory,
):
    client, (_, config), _, stored, _, _ = schedule_inventory
    config = dataclasses.replace(config, paused=True, description="Definition pause")
    handle = client.get_schedule_handle(config.schedule_id)
    handle.describe.side_effect = RPCError("not found", RPCStatusCode.NOT_FOUND, b"")
    with patch(
        "tfc.temporal.schedules.manager.a_create_or_update_schedule",
        side_effect=_failed_workflow_task(),
    ):
        asyncio.run(a_register_schedules(client, [config]))

    handle.delete.assert_not_awaited()
    assert stored[config.schedule_id].state.paused is True
    assert stored[config.schedule_id].state.note == config.description


def test_failed_workflow_task_describe_error_does_not_delete(schedule_inventory):
    client, (config, _), _, _, _, _ = schedule_inventory
    handle = client.get_schedule_handle(config.schedule_id)
    client.list_schedules = AsyncMock(return_value=_AsyncIterMock([]))
    error = RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b"")
    handle.describe.side_effect = error
    with (
        patch(
            "tfc.temporal.schedules.manager.a_create_or_update_schedule",
            side_effect=_failed_workflow_task(),
        ),
        pytest.raises(RPCError) as exc,
    ):
        asyncio.run(a_register_schedules(client, [config]))

    assert exc.value is error
    handle.delete.assert_not_awaited()
    client.create_schedule.assert_not_awaited()


def test_failed_workflow_task_recreates_only_the_failed_sibling(schedule_inventory):
    client, configs, _, stored, _, _ = schedule_inventory
    failed, normal = configs
    _pause_for_maintenance(stored[failed.schedule_id])
    failed_handle = client.get_schedule_handle(failed.schedule_id)
    failed_handle.update.side_effect = _failed_workflow_task()
    normal_state = ScheduleState(note="Unpaused by operator", paused=False)
    stored[normal.schedule_id] = _build_schedule_for_config(
        dataclasses.replace(normal, interval_seconds=60)
    )
    stored[normal.schedule_id].state = normal_state
    normal_handle = client.get_schedule_handle(normal.schedule_id)

    asyncio.run(a_register_schedules(client, configs))

    _assert_recreated_with_operator_state(client, failed_handle, failed)
    normal_handle.update.assert_awaited_once()
    normal_handle.delete.assert_not_awaited()
    assert stored[normal.schedule_id].state == normal_state
    assert stored[normal.schedule_id].spec.intervals[0].every == normal.interval


@pytest.mark.parametrize(
    "already_running", [False, True], ids=["direct", "already-running"]
)
def test_failed_workflow_task_recreate_uses_visibility_when_describe_fails(
    schedule_inventory, already_running
):
    client, (config, _), _, _, _, _ = schedule_inventory
    handle = client.get_schedule_handle(config.schedule_id)
    handle.describe.side_effect = _failed_workflow_task()
    handle.update.side_effect = _failed_workflow_task()
    client.create_schedule = AsyncMock()

    # The SDK iterator fetches subsequent pages lazily as it is consumed.
    async def pages():
        for page in [
            [(config.schedule_id + "-old", False)],
            [(config.schedule_id, True)],
        ]:
            for entry_id, paused in page:
                yield SimpleNamespace(
                    id=entry_id,
                    schedule=SimpleNamespace(
                        state=SimpleNamespace(
                            paused=paused, note="paused by operator for maintenance"
                        ),
                        spec=ScheduleSpec(time_zone_name="Asia/Kolkata"),
                    ),
                )

    # A fresh cursor per call: the final check before delete lists again.
    client.list_schedules = AsyncMock(side_effect=lambda: pages())
    with patch(
        "tfc.temporal.schedules.manager.a_create_or_update_schedule",
        side_effect=ScheduleAlreadyRunningError()
        if already_running
        else _failed_workflow_task(),
    ):
        asyncio.run(a_register_schedules(client, [config]))

    assert client.list_schedules.await_count == 2
    schedule_id, schedule = client.create_schedule.await_args.args
    assert schedule.state.paused is True
    assert schedule_id == config.schedule_id
    assert schedule.state.note == "paused by operator for maintenance"
    assert schedule.spec.time_zone_name == "Asia/Kolkata"
    handle.delete.assert_awaited_once_with()


@pytest.mark.parametrize(
    "listing", ["missing", "error", "no-schedule", "no-state", "unknown-pause"]
)
def test_failed_workflow_task_describe_and_listing_fail_does_not_delete(
    schedule_inventory, listing
):
    client, (config, _), _, _, _, _ = schedule_inventory
    handle = client.get_schedule_handle(config.schedule_id)
    original = _failed_workflow_task()
    handle.describe.side_effect = original
    schedule = SimpleNamespace(state=SimpleNamespace(paused=None))
    if listing == "no-state":
        schedule.state = None
    entry = SimpleNamespace(
        id=config.schedule_id, schedule=None if listing == "no-schedule" else schedule
    )
    client.list_schedules = AsyncMock(
        return_value=_AsyncIterMock([] if listing == "missing" else [entry]),
        side_effect=RuntimeError("visibility unavailable")
        if listing == "error"
        else None,
    )
    with (
        patch(
            "tfc.temporal.schedules.manager.a_create_or_update_schedule",
            side_effect=_failed_workflow_task(),
        ),
        pytest.raises(RPCError) as exc,
    ):
        asyncio.run(a_register_schedules(client, [config]))

    assert exc.value is original
    handle.delete.assert_not_awaited()
    client.create_schedule.assert_not_awaited()


def test_failed_workflow_task_listing_error_mid_iteration_does_not_delete(
    schedule_inventory,
):
    client, (config, _), _, _, _, _ = schedule_inventory
    handle = client.get_schedule_handle(config.schedule_id)
    original = _failed_workflow_task()
    handle.describe.side_effect = original
    listing_error = RuntimeError("next visibility page unavailable")

    async def pages():
        yield SimpleNamespace(id=config.schedule_id + "-old")
        raise listing_error

    client.list_schedules = AsyncMock(return_value=pages())
    with (
        patch(
            "tfc.temporal.schedules.manager.a_create_or_update_schedule",
            side_effect=_failed_workflow_task(),
        ),
        patch("tfc.temporal.schedules.manager.logger.warning") as warning,
        pytest.raises(RPCError) as exc,
    ):
        asyncio.run(a_register_schedules(client, [config]))

    handle.delete.assert_not_awaited()
    client.create_schedule.assert_not_awaited()
    assert exc.value is original
    assert exc.value.__cause__ is not listing_error
    assert any(
        c.kwargs.get("schedule_id") == config.schedule_id
        and c.kwargs.get("error") == str(listing_error)
        for c in warning.call_args_list
    )


@pytest.mark.parametrize(
    "status",
    [RPCStatusCode.UNAVAILABLE, RPCStatusCode.DEADLINE_EXCEEDED],
    ids=["unavailable", "deadline-exceeded"],
)
def test_registration_stops_at_first_unavailable_error(schedule_inventory, status):
    client, (first, later), _, _, _, _ = schedule_inventory
    first_handle = client.get_schedule_handle(first.schedule_id)
    later_handle = client.get_schedule_handle(later.schedule_id)
    original = RPCError("Temporal offline", status, b"")
    first_handle.update.side_effect = original

    with pytest.raises(RPCError) as exc:
        asyncio.run(a_register_schedules(client, [first, later]))

    assert exc.value is original
    later_handle.describe.assert_not_called()
    later_handle.update.assert_not_called()
    later_handle.delete.assert_not_called()
    client.create_schedule.assert_not_called()


def test_registration_logs_prior_error_and_raises_unavailable_error(schedule_inventory):
    client, (first, offline), _, stored, _, _ = schedule_inventory
    earlier = RuntimeError("invalid schedule definition")
    unavailable = RPCError("Temporal offline", RPCStatusCode.UNAVAILABLE, b"")
    stored[offline.schedule_id] = _build_schedule_for_config(offline)
    client.get_schedule_handle(first.schedule_id).update.side_effect = earlier
    client.get_schedule_handle(offline.schedule_id).update.side_effect = unavailable
    with (
        patch("tfc.temporal.schedules.manager.logger.error") as log_error,
        pytest.raises(RPCError) as exc,
    ):
        asyncio.run(a_register_schedules(client, [first, offline]))

    assert exc.value is unavailable
    for config, error in [(first, earlier), (offline, unavailable)]:
        log_error.assert_any_call(
            "schedule_registration_failed",
            schedule_id=config.schedule_id,
            error=str(error),
        )


def test_fail_closed_registers_later_sibling_before_raising_first_error(
    schedule_inventory,
):
    client, configs, _, stored, _, _ = schedule_inventory
    failed, normal = configs
    stored[normal.schedule_id] = _build_schedule_for_config(normal)
    failed_handle = client.get_schedule_handle(failed.schedule_id)
    # First describe establishes existence. The recovery describe fails.
    original = _failed_workflow_task()
    failed_handle.describe.side_effect = [
        SimpleNamespace(schedule=stored[failed.schedule_id]),
        original,
    ]
    failed_handle.update.side_effect = _failed_workflow_task()
    client.list_schedules = AsyncMock(return_value=_AsyncIterMock([]))
    with pytest.raises(RPCError) as exc:
        asyncio.run(a_register_schedules(client, configs))
    assert exc.value is original
    failed_handle.delete.assert_not_awaited()
    client.get_schedule_handle(normal.schedule_id).update.assert_awaited_once()
    client.create_schedule.assert_not_awaited()


def test_failed_workflow_task_unlimited_count_is_normalized_before_delete(
    schedule_inventory,
):
    client, (config, _), _, stored, _, _ = schedule_inventory
    sid = config.schedule_id
    stored[sid].state = ScheduleState(
        paused=True, note="kept", limited_actions=False, remaining_actions=7
    )
    handle = client.get_schedule_handle(sid)
    handle.update.side_effect = _failed_workflow_task()

    asyncio.run(a_register_schedules(client, [config]))

    handle.delete.assert_awaited_once_with()
    created = stored[sid]
    assert created.state == ScheduleState(paused=True, note="kept")


@pytest.mark.parametrize("limited", [True, False])
def test_failed_workflow_task_invalid_action_limit_deletes_nothing(
    schedule_inventory, limited
):
    client, (config, _), _, stored, _, _ = schedule_inventory
    sid = config.schedule_id
    # limited=False breaks the create rule: an unlimited schedule with a
    # nonzero count. limited=True passes that rule; the negative count is
    # refused by the extra conservative check.
    stored[sid].state = ScheduleState(limited_actions=limited, remaining_actions=-1)
    live = stored[sid]
    handle = client.get_schedule_handle(sid)
    handle.update.side_effect = _failed_workflow_task()

    with pytest.raises(ValueError, match="It was not deleted"):
        asyncio.run(a_register_schedules(client, [config]))

    handle.delete.assert_not_awaited()
    client.create_schedule.assert_not_awaited()
    assert stored[sid] is live


@pytest.mark.parametrize("change", ["pause", "version"])
def test_failed_workflow_task_schedule_changed_before_delete_is_not_deleted(
    schedule_inventory, change
):
    client, (config, _), _, stored, _, _ = schedule_inventory
    sid = config.schedule_id
    stored[sid].state = ScheduleState(paused=False)
    handle = client.get_schedule_handle(sid)
    handle.update.side_effect = _failed_workflow_task()
    describe = handle.describe.side_effect
    operator_state = ScheduleState(paused=True, note="paused in the UI")
    changed = []

    async def describe_live():
        current = await describe()
        if changed and change == "version":
            current.raw_description.conflict_token = b"2"
        return current

    def operator_writes(event, **fields):
        # Lands between the recovery read and the final check.
        if event == "schedule_failed_workflow_task":
            changed.append(event)
            if change == "pause":
                stored[sid].state = operator_state

    handle.describe.side_effect = describe_live
    with (
        patch(
            "tfc.temporal.schedules.manager.logger.warning",
            side_effect=operator_writes,
        ),
        patch("tfc.temporal.schedules.manager.logger.error") as log_error,
        pytest.raises(RuntimeError, match="not deleted"),
    ):
        asyncio.run(a_register_schedules(client, [config]))

    assert changed
    handle.delete.assert_not_awaited()
    client.create_schedule.assert_not_awaited()
    if change == "pause":
        assert stored[sid].state is operator_state
    # Nothing was deleted, so no stale receipt is left to re-pause it later.
    assert cache.get(_restore_receipt_key(sid)) is None
    assert any(
        c.args == ("schedule_recreate_skipped_changed",)
        and c.kwargs["schedule_id"] == sid
        for c in log_error.call_args_list
    )


def test_failed_recreate_restores_the_pre_delete_schedule(schedule_inventory):
    client, (config, _), _, stored, _, _ = schedule_inventory
    sid = config.schedule_id
    _pause_for_maintenance(stored[sid])
    before = stored[sid]
    handle = client.get_schedule_handle(sid)
    update = handle.update.side_effect
    handle.update.side_effect = _failed_workflow_task()
    create = client.create_schedule.side_effect
    failure = RPCError("create rejected", RPCStatusCode.INVALID_ARGUMENT, b"")
    attempts = []

    async def first_create_fails(schedule_id, schedule, *, trigger_immediately):
        attempts.append(schedule)
        if len(attempts) == 1:
            raise failure
        await create(schedule_id, schedule, trigger_immediately=trigger_immediately)

    client.create_schedule.side_effect = first_create_fails
    with (
        patch("tfc.temporal.schedules.manager.logger.error") as log_error,
        pytest.raises(RPCError) as exc,
    ):
        asyncio.run(a_register_schedules(client, [config]))

    assert exc.value is failure
    handle.delete.assert_awaited_once_with()
    assert len(attempts) == 2
    restored = stored[sid]
    assert restored is attempts[1]
    assert restored.state == ScheduleState(
        paused=True,
        note="paused by operator for maintenance",
        limited_actions=True,
        remaining_actions=7,
    )
    assert restored.spec.time_zone_name == "Asia/Kolkata"
    # The pre-delete definition, not the one from config.
    assert restored.action is before.action
    assert restored.spec.intervals[0].every == timedelta(seconds=60)
    [fields] = [
        c.kwargs
        for c in log_error.call_args_list
        if c.args == ("schedule_recreate_failed_restored",)
    ]
    assert fields["paused"] is True
    assert fields["create_error"] == str(failure)
    assert cache.get(_restore_receipt_key(sid)) is None

    # The next registration updates the restored schedule in place.
    handle.update.side_effect = update
    asyncio.run(a_register_schedules(client, [config]))

    current = stored[sid]
    assert current.state.paused is True
    assert current.state.note == "paused by operator for maintenance"
    assert current.spec.time_zone_name == "Asia/Kolkata"
    assert current.action.args[0].activity_name == config.activity_name
    assert len(attempts) == 2


def _assert_next_registration_restores_the_receipt(client, config, stored, create):
    sid = config.schedule_id
    assert cache.get(_restore_receipt_key(sid)) == {
        "paused": True,
        "note": "paused by operator for maintenance",
        "time_zone_name": "Asia/Kolkata",
    }
    # Temporal answers again; the retry finds no schedule and creates it.
    client.create_schedule.side_effect = create
    asyncio.run(a_register_schedules(client, [config]))

    current = stored[sid]
    assert current.state.paused is True
    assert current.state.note == "paused by operator for maintenance"
    assert current.spec.time_zone_name == "Asia/Kolkata"
    assert current.spec.intervals[0].every == timedelta(seconds=300)
    assert current.action.args[0].activity_name == config.activity_name
    assert cache.get(_restore_receipt_key(sid)) is None


def test_failed_recreate_and_failed_restore_log_the_snapshot(schedule_inventory):
    client, (config, _), _, stored, _, _ = schedule_inventory
    sid = config.schedule_id
    _pause_for_maintenance(stored[sid])
    handle = client.get_schedule_handle(sid)
    handle.update.side_effect = _failed_workflow_task()
    create = client.create_schedule.side_effect
    failure = RPCError("create rejected", RPCStatusCode.INVALID_ARGUMENT, b"")
    client.create_schedule.side_effect = failure

    with (
        patch("tfc.temporal.schedules.manager.logger.error") as log_error,
        pytest.raises(RPCError) as exc,
    ):
        asyncio.run(a_register_schedules(client, [config]))

    assert exc.value is failure
    assert client.create_schedule.await_count == 2
    assert sid not in stored
    [fields] = [
        c.kwargs
        for c in log_error.call_args_list
        if c.args == ("schedule_restore_failed",)
    ]
    assert fields["paused"] is True
    assert fields["note"] == "paused by operator for maintenance"
    assert fields["time_zone_name"] == "Asia/Kolkata"

    _assert_next_registration_restores_the_receipt(client, config, stored, create)


def test_unsaved_restore_receipt_deletes_nothing(schedule_inventory):
    client, (config, _), _, stored, _, _ = schedule_inventory
    sid = config.schedule_id
    _pause_for_maintenance(stored[sid])
    before = stored[sid]
    handle = client.get_schedule_handle(sid)
    handle.update.side_effect = _failed_workflow_task()
    cache_down = ConnectionError("cache unavailable")

    with (
        patch.object(cache, "aset", AsyncMock(side_effect=cache_down)),
        pytest.raises(ConnectionError) as exc,
    ):
        asyncio.run(a_register_schedules(client, [config]))

    assert exc.value is cache_down
    handle.delete.assert_not_awaited()
    client.create_schedule.assert_not_awaited()
    assert stored[sid] is before


def test_unreadable_restore_receipt_creates_nothing(schedule_inventory):
    client, (_, config), _, stored, _, _ = schedule_inventory
    cache_down = ConnectionError("cache unavailable")

    with (
        patch.object(cache, "aget", AsyncMock(side_effect=cache_down)),
        pytest.raises(ConnectionError),
    ):
        asyncio.run(a_register_schedules(client, [config]))

    client.create_schedule.assert_not_awaited()
    assert config.schedule_id not in stored


def _error_events(log_error):
    return [c.args[0] for c in log_error.call_args_list]


def test_delete_timeout_that_deleted_still_recreates_with_state(schedule_inventory):
    client, (config, _), _, stored, _, _ = schedule_inventory
    sid = config.schedule_id
    _pause_for_maintenance(stored[sid])
    handle = client.get_schedule_handle(sid)
    handle.update.side_effect = _failed_workflow_task()
    delete = handle.delete.side_effect

    async def delete_then_time_out():
        await delete()
        raise RPCError("delete timed out", RPCStatusCode.DEADLINE_EXCEEDED, b"")

    handle.delete.side_effect = delete_then_time_out

    asyncio.run(a_register_schedules(client, [config]))

    _assert_recreated_with_operator_state(client, handle, config)
    assert stored[sid] is client.create_schedule.await_args.args[1]


def test_delete_that_failed_leaves_schedule_and_restores_nothing(
    schedule_inventory,
):
    client, (config, _), _, stored, _, _ = schedule_inventory
    sid = config.schedule_id
    _pause_for_maintenance(stored[sid])
    before = stored[sid]
    handle = client.get_schedule_handle(sid)
    handle.update.side_effect = _failed_workflow_task()
    handle.delete.side_effect = RPCError("delete refused", RPCStatusCode.INTERNAL, b"")

    async def create(schedule_id, schedule, *, trigger_immediately):
        if schedule_id in stored:
            raise ScheduleAlreadyRunningError()
        stored[schedule_id] = schedule

    client.create_schedule.side_effect = create

    with pytest.raises(ScheduleAlreadyRunningError):
        asyncio.run(a_register_schedules(client, [config]))

    handle.delete.assert_awaited_once_with()
    client.create_schedule.assert_awaited_once()
    assert stored[sid] is before


def test_restore_that_finds_the_schedule_does_not_report_it_deleted(
    schedule_inventory,
):
    client, (config, _), _, stored, _, _ = schedule_inventory
    sid = config.schedule_id
    _pause_for_maintenance(stored[sid])
    handle = client.get_schedule_handle(sid)
    handle.update.side_effect = _failed_workflow_task()
    timeout = RPCError("create timed out", RPCStatusCode.DEADLINE_EXCEEDED, b"")

    async def create_lands_then_fails(schedule_id, schedule, *, trigger_immediately):
        if schedule_id in stored:
            raise ScheduleAlreadyRunningError()
        stored[schedule_id] = schedule
        raise timeout

    client.create_schedule.side_effect = create_lands_then_fails

    with (
        patch("tfc.temporal.schedules.manager.logger.error") as log_error,
        pytest.raises(RPCError) as exc,
    ):
        asyncio.run(a_register_schedules(client, [config]))

    assert exc.value is timeout
    assert client.create_schedule.await_count == 2
    assert sid in stored
    events = _error_events(log_error)
    assert "schedule_restore_skipped_exists" in events
    assert "schedule_restore_failed" not in events
    [fields] = [
        c.kwargs
        for c in log_error.call_args_list
        if c.args == ("schedule_restore_skipped_exists",)
    ]
    assert fields["paused"] is True
    assert fields["note"] == "paused by operator for maintenance"
    assert fields["time_zone_name"] == "Asia/Kolkata"


def _listed_entry(schedule_id):
    return SimpleNamespace(
        id=schedule_id,
        schedule=SimpleNamespace(
            state=SimpleNamespace(
                paused=True, note="paused by operator for maintenance"
            ),
            spec=ScheduleSpec(time_zone_name="Asia/Kolkata"),
        ),
    )


def test_visibility_path_failed_create_and_restore_log_the_listed_state(
    schedule_inventory,
):
    client, (config, _), _, stored, _, _ = schedule_inventory
    sid = config.schedule_id
    handle = client.get_schedule_handle(sid)
    handle.describe.side_effect = _failed_workflow_task()
    handle.update.side_effect = _failed_workflow_task()
    client.list_schedules = AsyncMock(
        side_effect=lambda: _AsyncIterMock([_listed_entry(sid)])
    )
    create = client.create_schedule.side_effect
    failure = RPCError("create rejected", RPCStatusCode.INVALID_ARGUMENT, b"")
    client.create_schedule.side_effect = failure

    with (
        patch(
            "tfc.temporal.schedules.manager.a_create_or_update_schedule",
            side_effect=_failed_workflow_task(),
        ),
        patch("tfc.temporal.schedules.manager.logger.error") as log_error,
        pytest.raises(RPCError) as exc,
    ):
        asyncio.run(a_register_schedules(client, [config]))

    assert exc.value is failure
    handle.delete.assert_awaited_once_with()
    assert client.create_schedule.await_count == 2
    assert sid not in stored
    [fields] = [
        c.kwargs
        for c in log_error.call_args_list
        if c.args == ("schedule_restore_failed",)
    ]
    assert fields["paused"] is True
    assert fields["note"] == "paused by operator for maintenance"
    assert fields["time_zone_name"] == "Asia/Kolkata"

    _assert_next_registration_restores_the_receipt(client, config, stored, create)


def test_final_listing_error_is_not_reported_as_a_change(schedule_inventory):
    client, (config, _), _, _, _, _ = schedule_inventory
    sid = config.schedule_id
    handle = client.get_schedule_handle(sid)
    handle.describe.side_effect = _failed_workflow_task()
    handle.update.side_effect = _failed_workflow_task()
    listing_error = RuntimeError("visibility unavailable")
    client.list_schedules = AsyncMock(
        side_effect=[_AsyncIterMock([_listed_entry(sid)]), listing_error]
    )

    with (
        patch(
            "tfc.temporal.schedules.manager.a_create_or_update_schedule",
            side_effect=_failed_workflow_task(),
        ),
        patch("tfc.temporal.schedules.manager.logger.error") as log_error,
        pytest.raises(RuntimeError) as exc,
    ):
        asyncio.run(a_register_schedules(client, [config]))

    assert exc.value is listing_error
    handle.delete.assert_not_awaited()
    client.create_schedule.assert_not_awaited()
    events = _error_events(log_error)
    assert "schedule_recreate_skipped_unreadable" in events
    assert "schedule_recreate_skipped_changed" not in events


class _AsyncIterMock:
    """Minimal async iterator that yields a fixed list — mocks the value
    returned by ``client.list_schedules`` so ``a_list_schedules`` can iterate."""

    def __init__(self, items):
        self._items = list(items)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._items:
            raise StopAsyncIteration
        return self._items.pop(0)


def test_the_github_head_poll_is_scheduled_every_ten_minutes():
    from tfc.temporal.schedules.simulate import SIMULATE_SCHEDULES

    [schedule] = [
        item for item in SIMULATE_SCHEDULES if item.schedule_id == "harness-github-poll"
    ]
    assert schedule.activity_name == "poll_harness_github_heads"
    assert schedule.interval_seconds == 600
    assert schedule.queue == "default"


def test_the_webhooks_schedules_are_registered_once_on_the_webhooks_queue():
    from tfc.temporal.schedules import ALL_SCHEDULES
    from webhooks.temporal import QUEUE, get_activities, get_workflows
    from webhooks.temporal.workflows import (
        WebhooksHealthWorkflow,
        WebhooksRetentionWorkflow,
    )

    ids = [schedule.schedule_id for schedule in ALL_SCHEDULES]
    assert len(ids) == len(set(ids))
    expected = {
        "webhooks-health": (WebhooksHealthWorkflow, "webhooks_health_pass"),
        "webhooks-retention": (WebhooksRetentionWorkflow, "webhooks_retention_pass"),
    }
    # What the registry registers for the webhooks queue's worker.
    activity_names = {
        defn.name
        for act in get_activities()
        if (defn := getattr(act, "__temporal_activity_definition", None))
    }
    for schedule_id, (workflow_class, activity_name) in expected.items():
        assert ids.count(schedule_id) == 1
        [schedule] = [s for s in ALL_SCHEDULES if s.schedule_id == schedule_id]
        assert schedule.queue == QUEUE
        assert schedule.workflow_class is workflow_class
        assert workflow_class in get_workflows()
        assert activity_name in activity_names
        built = _build_schedule_for_config(schedule)
        assert built.action.task_queue == QUEUE
        assert built.action.id == f"scheduled-{schedule_id}"


def test_webhooks_schedules_are_opt_in_on_hosted(monkeypatch):
    from tfc.temporal.schedules import get_all_schedules
    from webhooks import config as webhooks_config

    monkeypatch.delenv("WEBHOOKS_SCHEDULES_ENABLED", raising=False)
    monkeypatch.setattr(webhooks_config, "is_hosted", lambda: True)

    hosted_default_ids = {s.schedule_id for s in get_all_schedules()}
    assert "webhooks-health" not in hosted_default_ids
    assert "webhooks-retention" not in hosted_default_ids

    monkeypatch.setenv("WEBHOOKS_SCHEDULES_ENABLED", "true")
    hosted_opt_in_ids = {s.schedule_id for s in get_all_schedules()}
    assert "webhooks-health" in hosted_opt_in_ids
    assert "webhooks-retention" in hosted_opt_in_ids

    monkeypatch.delenv("WEBHOOKS_SCHEDULES_ENABLED", raising=False)
    monkeypatch.setattr(webhooks_config, "is_hosted", lambda: False)
    self_hosted_ids = {s.schedule_id for s in get_all_schedules()}
    assert "webhooks-health" in self_hosted_ids
    assert "webhooks-retention" in self_hosted_ids


def test_stale_task_runner_lifecycle_marker_pauses_and_auto_unpauses(monkeypatch):
    from temporalio.client import Schedule, ScheduleActionStartWorkflow
    from temporalio.converter import DataConverter

    from tfc.temporal.schedules.manager import (
        STALE_TASK_RUNNER_PAUSE_MARKER,
        reconcile_stale_task_runner_schedules,
    )

    converter = DataConverter.default.payload_converter
    monkeypatch.setattr(
        "tfc.temporal.common.registry._import_temporal_activity_modules",
        lambda: None,
    )
    _ACTIVITY_REGISTRY.clear()
    _ACTIVITY_REGISTRY["active_test_activity"] = {"queue": "default"}

    def _raw_task_runner_schedule(
        activity_name: str, *, paused: bool = False, note: str = ""
    ) -> Schedule:
        payload = converter.to_payload(
            TaskRunnerInput(
                activity_name=activity_name,
                args=[],
                kwargs={},
                queue="default",
            )
        )
        action = ScheduleActionStartWorkflow(
            "TaskRunnerWorkflow",
            id=f"scheduled-{activity_name}",
            task_queue="default",
        )
        action.args = [payload]
        return Schedule(
            action=action,
            spec=ScheduleSpec(),
            state=ScheduleState(paused=paused, note=note),
        )

    stored: dict[str, Schedule] = {
        "stale-schedule": _raw_task_runner_schedule(
            "retired_activity", paused=False, note="Schedule for retired_activity"
        ),
        "stale-for-update": _raw_task_runner_schedule(
            "retired_for_update", paused=False, note="Schedule for retired_for_update"
        ),
        "op-paused-stale": _raw_task_runner_schedule(
            "retired_activity", paused=True, note="Paused for incident 99"
        ),
        "op-paused-active": _raw_task_runner_schedule(
            "active_test_activity",
            paused=True,
            note="Paused by operator maintenance",
        ),
        "non-taskrunner": Schedule(
            action=ScheduleActionStartWorkflow(
                "SQLRetentionWorkflow",
                id="scheduled-non-taskrunner",
                task_queue="default",
            ),
            spec=ScheduleSpec(),
            state=ScheduleState(paused=False, note="Retention"),
        ),
    }

    handles: dict[str, MagicMock] = {}

    def _get_handle(schedule_id: str) -> MagicMock:
        if schedule_id not in handles:

            async def describe():
                return SimpleNamespace(
                    schedule=stored[schedule_id],
                    raw_description=SimpleNamespace(conflict_token=b"1"),
                )

            async def pause(*, note=None):
                stored[schedule_id].state.paused = True
                if note is not None:
                    stored[schedule_id].state.note = note

            async def unpause(*, note=None):
                stored[schedule_id].state.paused = False
                if note is not None:
                    stored[schedule_id].state.note = note

            async def update(updater):
                result = await updater(SimpleNamespace(description=await describe()))
                stored[schedule_id] = result.schedule

            handles[schedule_id] = MagicMock(
                describe=AsyncMock(side_effect=describe),
                pause=AsyncMock(side_effect=pause),
                unpause=AsyncMock(side_effect=unpause),
                update=AsyncMock(side_effect=update),
            )
        return handles[schedule_id]

    client = MagicMock()
    client.data_converter = DataConverter.default
    client.get_schedule_handle.side_effect = _get_handle
    client.list_schedules = AsyncMock(
        side_effect=lambda: _AsyncIterMock(
            [
                SimpleNamespace(
                    id=sid,
                    schedule=SimpleNamespace(
                        action=SimpleNamespace(workflow=sched.action.workflow)
                    ),
                )
                for sid, sched in stored.items()
            ]
        )
    )

    first = reconcile_stale_task_runner_schedules(client)
    assert set(first["paused"]) == {"stale-schedule", "stale-for-update"}
    assert first["unpaused"] == []
    assert stored["stale-schedule"].state.paused is True
    assert STALE_TASK_RUNNER_PAUSE_MARKER in stored["stale-schedule"].state.note
    # Operator-paused and non-TaskRunner schedules are untouched.
    assert stored["op-paused-stale"].state == ScheduleState(
        paused=True, note="Paused for incident 99"
    )
    handles["op-paused-stale"].pause.assert_not_awaited()
    assert stored["op-paused-active"].state == ScheduleState(
        paused=True, note="Paused by operator maintenance"
    )
    handles["op-paused-active"].unpause.assert_not_awaited()
    assert stored["non-taskrunner"].state.paused is False
    assert "non-taskrunner" not in handles

    # Repeating reconciliation while still stale does not re-pause.
    second = reconcile_stale_task_runner_schedules(client)
    assert second == {"paused": [], "unpaused": []}
    assert handles["stale-schedule"].pause.await_count == 1

    # Re-registering activities unpauses marker-paused schedules both via
    # a_register_schedules update AND via reconciliation, while operator pauses stay paused.
    _ACTIVITY_REGISTRY["retired_activity"] = {"queue": "default"}
    _ACTIVITY_REGISTRY["retired_for_update"] = {"queue": "default"}

    asyncio.run(
        a_register_schedules(
            client,
            [
                ScheduleConfig(
                    schedule_id="stale-for-update",
                    activity_name="retired_for_update",
                    interval_seconds=60,
                    queue="default",
                ),
                ScheduleConfig(
                    schedule_id="op-paused-active",
                    activity_name="active_test_activity",
                    interval_seconds=60,
                    queue="default",
                ),
            ],
        )
    )
    assert stored["stale-for-update"].state.paused is False
    assert STALE_TASK_RUNNER_PAUSE_MARKER not in stored["stale-for-update"].state.note
    assert stored["op-paused-active"].state == ScheduleState(
        paused=True, note="Paused by operator maintenance"
    )

    third = reconcile_stale_task_runner_schedules(client)
    assert third == {"paused": [], "unpaused": ["stale-schedule"]}
    assert stored["stale-schedule"].state.paused is False
    assert stored["op-paused-stale"].state == ScheduleState(
        paused=True, note="Paused for incident 99"
    )


def test_reconcile_stale_task_runner_handles_not_found_and_dict_payloads(monkeypatch):
    from temporalio.client import Schedule, ScheduleActionStartWorkflow

    from tfc.temporal.schedules.manager import (
        STALE_TASK_RUNNER_PAUSE_MARKER,
        reconcile_stale_task_runner_schedules,
    )

    monkeypatch.setattr(
        "tfc.temporal.common.registry._import_temporal_activity_modules",
        lambda: None,
    )
    _ACTIVITY_REGISTRY.clear()

    action = ScheduleActionStartWorkflow(
        "TaskRunnerWorkflow", id="scheduled-dict", task_queue="default"
    )
    action.args = [{"activity_name": "dict_missing_activity"}]
    sched = Schedule(
        action=action,
        spec=ScheduleSpec(),
        state=ScheduleState(paused=False, note="running"),
    )

    missing_handle = MagicMock(
        describe=AsyncMock(
            side_effect=RPCError("not found", RPCStatusCode.NOT_FOUND, b"")
        )
    )
    dict_handle = MagicMock(
        describe=AsyncMock(
            return_value=SimpleNamespace(
                schedule=sched,
                raw_description=SimpleNamespace(conflict_token=b"1"),
            )
        ),
        pause=AsyncMock(),
    )

    client = MagicMock()
    client.get_schedule_handle.side_effect = lambda sid: (
        missing_handle if sid == "gone" else dict_handle
    )
    client.list_schedules = AsyncMock(
        return_value=_AsyncIterMock(
            [SimpleNamespace(id="gone"), SimpleNamespace(id="dict-schedule")]
        )
    )

    result = reconcile_stale_task_runner_schedules(client)
    assert result == {"paused": ["dict-schedule"], "unpaused": []}
    pause_note = dict_handle.pause.await_args.kwargs["note"]
    assert STALE_TASK_RUNNER_PAUSE_MARKER in pause_note
    assert "dict_missing_activity" in pause_note
