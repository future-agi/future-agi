import ast
import importlib
import importlib.util
import inspect
import textwrap

from tfc.temporal.common.registry import (
    TEMPORAL_ACTIVITY_MODULES,
    _import_temporal_activity_modules,
)
from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY
from tfc.temporal.schedules import ALL_SCHEDULES
from tfc.temporal.schedules.agentcc_managed import AGENTCC_MANAGED_SCHEDULES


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


def test_every_schedule_runs_a_registered_activity():
    # The worker imports these modules before it registers schedules, so each
    # schedule's activity has to be in the registry by then.
    _import_temporal_activity_modules()

    missing = sorted(
        (s.schedule_id, s.activity_name)
        for s in ALL_SCHEDULES
        if s.activity_name not in _ACTIVITY_REGISTRY
    )
    assert missing == []


def _imports_in_body(func):
    tree = ast.parse(textwrap.dedent(inspect.getsource(func)))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            yield node.module, [alias.name for alias in node.names]


def test_managed_activities_import_what_they_run():
    # Each managed activity imports its service when it runs; every module and
    # name it imports has to exist in this build.
    ee_installed = importlib.util.find_spec("ee") is not None
    unresolved = []
    for schedule in AGENTCC_MANAGED_SCHEDULES:
        func = _ACTIVITY_REGISTRY[schedule.activity_name]["func"]
        for module_name, names in _imports_in_body(func):
            if module_name.startswith("ee.") and not ee_installed:
                continue
            try:
                module = importlib.import_module(module_name)
            except ImportError:
                unresolved.append((schedule.activity_name, module_name))
                continue
            unresolved.extend(
                (schedule.activity_name, f"{module_name}.{name}")
                for name in names
                if not hasattr(module, name)
            )
    assert unresolved == []
