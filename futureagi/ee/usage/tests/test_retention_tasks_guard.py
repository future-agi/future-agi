"""Tests for guarded import and warning behavior in ``ee.usage.tasks.retention``."""

from __future__ import annotations

import builtins
import importlib
import sys
from types import ModuleType
from unittest.mock import MagicMock

import pytest

_MODULE_NAME = "ee.usage.tasks.retention"
_CLOUD_MODULE = "ee.cloud.tasks.retention"


def _clear_retention_module(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sys.modules, _MODULE_NAME, raising=False)


def test_import_without_ee_cloud_logs_warning_and_exposes_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_retention_module(monkeypatch)
    real_import = builtins.__import__

    def import_without_cloud(name, *args, **kwargs):
        if name == "ee.cloud" or name.startswith("ee.cloud."):
            raise ModuleNotFoundError(f"No module named {name!r}", name="ee.cloud")
        return real_import(name, *args, **kwargs)

    mock_logger = MagicMock()
    monkeypatch.setattr(builtins, "__import__", import_without_cloud)
    monkeypatch.setattr("structlog.get_logger", lambda *_a, **_kw: mock_logger)

    mod = importlib.import_module(_MODULE_NAME)

    assert mod.RETENTION_DELETION_AVAILABLE is False
    assert mod.soft_delete_expired_data is None
    assert mod.hard_delete_expired_data is None
    mock_logger.warning.assert_called_once()
    args, kwargs = mock_logger.warning.call_args
    assert args == ("retention_tasks_unavailable",)
    assert kwargs["dependency"] == _CLOUD_MODULE
    assert "will not run" in kwargs["detail"]


def test_import_with_ee_cloud_aliases_canonical_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_retention_module(monkeypatch)
    fake_cloud = ModuleType("ee.cloud")
    fake_tasks = ModuleType("ee.cloud.tasks")
    fake_retention = ModuleType(_CLOUD_MODULE)
    fake_retention.soft_delete_expired_data = lambda: {"org-1": {"traces": 1}}
    fake_retention.hard_delete_expired_data = lambda: {"traces": 1}
    fake_tasks.retention = fake_retention
    fake_cloud.tasks = fake_tasks

    monkeypatch.setitem(sys.modules, "ee.cloud", fake_cloud)
    monkeypatch.setitem(sys.modules, "ee.cloud.tasks", fake_tasks)
    monkeypatch.setitem(sys.modules, _CLOUD_MODULE, fake_retention)

    mod = importlib.import_module(_MODULE_NAME)

    assert mod is fake_retention
    assert sys.modules[_MODULE_NAME] is fake_retention


def test_import_reraises_unrelated_module_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_retention_module(monkeypatch)
    real_import = builtins.__import__

    def import_broken_dep(name, *args, **kwargs):
        if name == "ee.cloud" or name.startswith("ee.cloud."):
            raise ModuleNotFoundError(
                "No module named 'some_missing_dep'", name="some_missing_dep"
            )
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_broken_dep)

    with pytest.raises(ModuleNotFoundError, match="some_missing_dep"):
        importlib.import_module(_MODULE_NAME)


def test_temporal_schedule_activities_skip_safely_with_guarded_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_retention_module(monkeypatch)
    real_import = builtins.__import__

    def import_without_cloud(name, *args, **kwargs):
        if name == "ee.cloud" or name.startswith("ee.cloud."):
            raise ModuleNotFoundError(f"No module named {name!r}", name="ee.cloud")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_cloud)
    from tfc.temporal.schedules import retention as schedule_retention

    assert schedule_retention.soft_delete_expired_data_activity._original_func() == {}
    assert schedule_retention.hard_delete_expired_data_activity._original_func() == {}
