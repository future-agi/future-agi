"""A schedule module that nothing registers never runs, and nothing says so.

Every ``ScheduleConfig`` defined in this package must be in ``ALL_SCHEDULES``,
or its module must be listed below with the reason it is not.
"""

import importlib
import pkgutil

import pytest

import tfc.temporal.schedules as schedules_package
from tfc.temporal.schedules import ALL_SCHEDULES
from tfc.temporal.schedules.config import ScheduleConfig

NOT_REGISTERED = {
    "agentcc_batches": "off on purpose: the console accepts no batch submission",
    "omega_hub": "registered only where the Agent Hub package is installed",
    "webhooks": "on hosted installs, only with WEBHOOKS_SCHEDULES_ENABLED=true",
}

MODULES = [
    module.name
    for module in pkgutil.iter_modules(schedules_package.__path__)
    if not module.ispkg
]


def defined_schedule_ids(module) -> set[str]:
    """The ids in the module's own lists of schedules."""
    return {
        item.schedule_id
        for value in vars(module).values()
        if isinstance(value, list)
        for item in value
        if isinstance(item, ScheduleConfig)
    }


def unregistered(module) -> set[str]:
    registered = {schedule.schedule_id for schedule in ALL_SCHEDULES}
    return defined_schedule_ids(module) - registered


@pytest.mark.parametrize("name", MODULES)
def test_each_schedule_is_registered_or_has_a_reason(name):
    if name in NOT_REGISTERED:
        pytest.skip(NOT_REGISTERED[name])
    module = importlib.import_module(f"{schedules_package.__name__}.{name}")
    missing = unregistered(module)
    assert not missing, (
        f"{name} defines {sorted(missing)}, which no worker runs: add its list to "
        "ALL_SCHEDULES, or add the module to NOT_REGISTERED with the reason"
    )


def test_each_exempt_module_exists():
    assert set(NOT_REGISTERED) <= set(MODULES)


def test_the_check_sees_a_schedule_that_is_not_registered():
    from tfc.temporal.schedules import agentcc_batches

    assert unregistered(agentcc_batches) == {"agentcc-batches"}
