"""Tests for guarded retention import and warning logs on self-hosted builds."""

from __future__ import annotations

import builtins
import importlib
import sys
from unittest.mock import MagicMock

import pytest

_RETENTION_MODULE = "ee.usage.tasks.retention"


def _isolate_retention_modules(monkeypatch) -> None:
    """Drop cached retention/ee.cloud modules and restore them after the test.

    ``monkeypatch.delitem`` only records keys that already exist, so a module
    first imported inside the test would otherwise leak into later tests. Seed
    each key with ``setitem`` first so teardown restores the original state
    (including "absent"), and do the same for the package attribute.
    """
    import ee.usage.tasks as tasks_pkg

    keys = {
        key for key in sys.modules if key == "ee.cloud" or key.startswith("ee.cloud.")
    }
    keys.add(_RETENTION_MODULE)
    for key in keys:
        monkeypatch.setitem(sys.modules, key, sys.modules.get(key))
        monkeypatch.delitem(sys.modules, key)
    monkeypatch.setattr(
        tasks_pkg, "retention", getattr(tasks_pkg, "retention", None), raising=False
    )
    monkeypatch.delattr(tasks_pkg, "retention")


def test_retention_alias_degrades_with_warning_when_ee_cloud_absent(monkeypatch):
    """Importing ee.usage.tasks.retention without ee.cloud succeeds with WARNING and None exports."""
    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "ee.cloud" or name.startswith("ee.cloud."):
            err = ModuleNotFoundError(f"No module named {name!r}", name=name)
            raise err
        return real_import(name, globals, locals, fromlist, level)

    _isolate_retention_modules(monkeypatch)

    warnings_logged: list[tuple[str, dict]] = []
    fake_logger = MagicMock()
    fake_logger.warning.side_effect = lambda event, **kw: warnings_logged.append(
        (event, kw)
    )

    monkeypatch.setattr(builtins, "__import__", fake_import)
    import structlog

    monkeypatch.setattr(structlog, "get_logger", lambda *a, **kw: fake_logger)

    mod = importlib.import_module("ee.usage.tasks.retention")
    assert mod.RETENTION_TASKS_AVAILABLE is False
    assert mod.soft_delete_expired_data is None
    assert mod.hard_delete_expired_data is None
    assert any(event == "retention_tasks_unavailable" for event, _ in warnings_logged)


def test_retention_alias_reraises_unrelated_module_not_found(monkeypatch):
    """ModuleNotFoundError for a non-ee.cloud dependency must propagate."""
    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "ee.cloud.tasks" or name.startswith("ee.cloud.tasks"):
            raise ModuleNotFoundError(
                "No module named 'broken_third_party_dep'",
                name="broken_third_party_dep",
            )
        return real_import(name, globals, locals, fromlist, level)

    _isolate_retention_modules(monkeypatch)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    with pytest.raises(ModuleNotFoundError, match="broken_third_party_dep"):
        importlib.import_module("ee.usage.tasks.retention")


def test_temporal_retention_activities_warn_when_ee_cloud_absent(monkeypatch):
    """Real retention probe with ee.cloud absent logs WARNING stating deletion did not run."""
    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "ee.cloud" or name.startswith("ee.cloud."):
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
        return real_import(name, globals, locals, fromlist, level)

    _isolate_retention_modules(monkeypatch)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    from tfc.temporal.schedules import retention as sched_retention

    recorded: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        sched_retention.logger,
        "warning",
        lambda event, **kw: recorded.append((event, kw)),
    )

    assert sched_retention.soft_delete_expired_data_activity() == {}
    assert sched_retention.hard_delete_expired_data_activity() == {}

    events = dict(recorded)
    assert "soft_delete_activity_skipped" in events
    assert "deletion did not run" in events["soft_delete_activity_skipped"].get(
        "detail", ""
    )
    assert "hard_delete_activity_skipped" in events
    assert "deletion did not run" in events["hard_delete_activity_skipped"].get(
        "detail", ""
    )
