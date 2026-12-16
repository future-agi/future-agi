"""Schedules a different build left behind are paused, not left failing on
every tick, and a later build that runs their activity un-pauses them."""

import asyncio
import dataclasses
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from temporalio.converter import DataConverter

from tfc.temporal.schedules.config import ScheduleConfig
from tfc.temporal.schedules.manager import (
    STALE_PAUSE_NOTE,
    _build_schedule_for_config,
    a_reconcile_stale_schedules,
)


class _AsyncIter:
    def __init__(self, items):
        self._items = list(items)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._items:
            raise StopAsyncIteration
        return self._items.pop(0)


def _config(schedule_id, activity, *, paused=False):
    return ScheduleConfig(
        schedule_id=schedule_id,
        activity_name=activity,
        interval_seconds=60,
        queue="default",
        paused=paused,
    )


def _encoded(schedule):
    """What describe() returns: the action's arguments still as payloads."""
    action = dataclasses.replace(
        schedule.action,
        args=DataConverter.default.payload_converter.to_payloads(
            list(schedule.action.args)
        ),
    )
    return dataclasses.replace(schedule, action=action)


class FakeTemporal:
    """Temporal's schedule boundary only: list, describe, pause, unpause."""

    def __init__(self, schedules):
        self.stored = {sid: _encoded(s) for sid, s in schedules.items()}
        self.client = MagicMock(spec=["list_schedules", "get_schedule_handle"])
        self.client.list_schedules = AsyncMock(
            side_effect=lambda: _AsyncIter(
                SimpleNamespace(id=sid) for sid in list(self.stored)
            )
        )
        self.client.get_schedule_handle.side_effect = self._handle

    def state(self, schedule_id):
        return self.stored[schedule_id].state

    def _set_state(self, schedule_id, paused, note):
        schedule = self.stored[schedule_id]
        self.stored[schedule_id] = dataclasses.replace(
            schedule,
            state=dataclasses.replace(schedule.state, paused=paused, note=note),
        )

    def _handle(self, schedule_id):
        async def describe():
            return SimpleNamespace(schedule=self.stored[schedule_id])

        async def pause(note):
            self._set_state(schedule_id, True, note)

        async def unpause(note):
            self._set_state(schedule_id, False, note)

        return SimpleNamespace(describe=describe, pause=pause, unpause=unpause)

    def register(self, schedules, activities):
        return asyncio.run(
            a_reconcile_stale_schedules(
                self.client, schedules, registered_activities=set(activities)
            )
        )


OLD = [_config("legacy-sweep", "legacy_sweep"), _config("shared", "shared_task")]
NEW = [_config("shared", "shared_task"), _config("new-drain", "new_drain")]


def _upgraded_install():
    """Temporal after the old build registered, then the new build's schedules
    were created (registration itself is covered elsewhere)."""
    return FakeTemporal(
        {
            **{c.schedule_id: _build_schedule_for_config(c) for c in OLD + NEW},
            "operator-paused": dataclasses.replace(
                _build_schedule_for_config(_config("operator-paused", "gone_task")),
                state=dataclasses.replace(
                    _build_schedule_for_config(
                        _config("operator-paused", "gone_task")
                    ).state,
                    paused=True,
                    note="Paused via API",
                ),
            ),
            "custom-workflow": dataclasses.replace(
                _build_schedule_for_config(_config("custom-workflow", "x")),
                action=dataclasses.replace(
                    _build_schedule_for_config(_config("custom-workflow", "x")).action,
                    workflow="SomeOtherWorkflow",
                ),
            ),
        }
    )


def test_schedule_whose_activity_is_gone_is_paused_not_deleted():
    temporal = _upgraded_install()

    paused, resumed = temporal.register(NEW, {"shared_task", "new_drain"})

    assert paused == ["legacy-sweep"]
    assert resumed == []
    assert temporal.state("legacy-sweep").paused is True
    assert temporal.state("legacy-sweep").note.startswith(STALE_PAUSE_NOTE)
    assert "'legacy_sweep'" in temporal.state("legacy-sweep").note
    # This build's schedules, an operator's pause and non-TaskRunner schedules
    # are left as they are.
    assert temporal.state("shared").paused is False
    assert temporal.state("new-drain").paused is False
    assert temporal.state("operator-paused").note == "Paused via API"
    assert temporal.state("custom-workflow").paused is False
    # A second run changes nothing.
    assert temporal.register(NEW, {"shared_task", "new_drain"}) == ([], [])


def test_rolling_back_and_forward_leaves_no_schedule_paused():
    temporal = _upgraded_install()
    temporal.register(NEW, {"shared_task", "new_drain"})

    # An older pod (or a rollback) registers: it pauses the newer schedule
    # and runs its own again.
    paused, resumed = temporal.register(OLD, {"shared_task", "legacy_sweep"})
    assert paused == ["new-drain"]
    assert resumed == ["legacy-sweep"]

    # Rolling forward again restores the newer build's schedule.
    paused, resumed = temporal.register(NEW, {"shared_task", "new_drain"})
    assert paused == ["legacy-sweep"]
    assert resumed == ["new-drain"]
    assert temporal.state("new-drain").paused is False
    assert temporal.state("operator-paused").paused is True


def test_auto_paused_schedule_this_build_defines_paused_stays_paused():
    temporal = _upgraded_install()
    temporal.register(OLD, {"shared_task", "legacy_sweep"})
    assert temporal.state("new-drain").paused is True

    definition = [_config("new-drain", "new_drain", paused=True)]
    activities = {"new_drain", "shared_task", "legacy_sweep"}
    assert temporal.register(definition, activities) == ([], [])
    assert temporal.state("new-drain").paused is True


def test_an_unreadable_schedule_is_skipped_and_the_rest_still_reconciled():
    temporal = _upgraded_install()
    temporal.stored["broken"] = temporal.stored.pop("custom-workflow")
    real_handle = temporal.client.get_schedule_handle.side_effect

    def handle(schedule_id):
        if schedule_id == "broken":
            return SimpleNamespace(describe=AsyncMock(side_effect=RuntimeError("x")))
        return real_handle(schedule_id)

    temporal.client.get_schedule_handle.side_effect = handle

    paused, _ = temporal.register(NEW, {"shared_task", "new_drain"})
    assert paused == ["legacy-sweep"]


@pytest.mark.parametrize("failure", [RuntimeError("unavailable"), AttributeError("x")])
def test_a_listing_failure_checks_nothing_and_does_not_fail(monkeypatch, failure):
    # Registration has already succeeded when this runs; a Temporal that
    # cannot list (or a stand-in client without list_schedules) must not turn
    # that into a failed command, and the activity modules are not imported.
    from tfc.temporal.common import registry

    imported = MagicMock()
    monkeypatch.setattr(registry, "_import_temporal_activity_modules", imported)
    client = MagicMock(spec=["list_schedules", "get_schedule_handle"])
    client.list_schedules = AsyncMock(side_effect=failure)

    result = asyncio.run(a_reconcile_stale_schedules(client, NEW))

    assert result == ([], [])
    imported.assert_not_called()
    client.get_schedule_handle.assert_not_called()


def test_a_client_without_list_schedules_does_not_fail():
    assert asyncio.run(a_reconcile_stale_schedules(object(), NEW)) == ([], [])


@pytest.mark.parametrize("model_hub_only", [False, True])
def test_the_command_reconciles_only_for_the_full_set(monkeypatch, model_hub_only):
    from django.core.management import call_command

    from tfc.management.commands import register_temporal_schedules as command

    reconcile = AsyncMock(return_value=(["legacy-sweep"], ["new-drain"]))
    monkeypatch.setattr(command, "a_reconcile_stale_schedules", reconcile)
    monkeypatch.setattr(command, "a_register_schedules", AsyncMock())
    monkeypatch.setattr(command, "get_client", AsyncMock(return_value=object()))

    args = ["--model-hub-only"] if model_hub_only else []
    call_command(command.Command(), *args)

    assert reconcile.await_count == (0 if model_hub_only else 1)
