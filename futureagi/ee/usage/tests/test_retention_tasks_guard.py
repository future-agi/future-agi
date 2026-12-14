"""Regression tests for optional self-hosted retention dependencies."""

from __future__ import annotations

import builtins
import importlib
import sys
from types import ModuleType
from unittest.mock import MagicMock

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

_MODULE_NAME = "ee.usage.tasks.retention"
_CLOUD_MODULE = "ee.cloud.tasks.retention"

pytestmark = pytest.mark.unit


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

    def import_broken_dependency(name, *args, **kwargs):
        if name == "ee.cloud" or name.startswith("ee.cloud."):
            raise ModuleNotFoundError(
                "No module named 'some_missing_dep'", name="some_missing_dep"
            )
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_broken_dependency)

    with pytest.raises(ModuleNotFoundError, match="some_missing_dep"):
        importlib.import_module(_MODULE_NAME)


@pytest.mark.parametrize(
    "command_name",
    [
        "switch_stripe_collection_method",
        "backfill_payg_metered_subscriptions",
        "analyze_billing_liability",
    ],
)
def test_stripe_commands_raise_cloud_only_error_without_ee_cloud(
    monkeypatch: pytest.MonkeyPatch, command_name: str
) -> None:
    for module_name in (
        "ee.cloud",
        "ee.cloud.billing",
        "ee.cloud.billing.stripe_service",
    ):
        monkeypatch.setitem(sys.modules, module_name, None)

    with pytest.raises(CommandError) as exc_info:
        if command_name == "analyze_billing_liability":
            call_command(command_name)
        else:
            call_command(command_name, "--dry-run")

    message = str(exc_info.value)
    assert command_name in message
    assert "Future AGI Cloud" in message
    assert "ee.cloud" in message


def test_temporal_retention_activities_warn_when_ee_cloud_absent(monkeypatch):
    """Real retention probe with ee.cloud absent logs WARNING stating deletion did not run."""
    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "ee.cloud" or name.startswith("ee.cloud."):
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
        return real_import(name, globals, locals, fromlist, level)

    for key in list(sys.modules):
        if (
            key == "ee.cloud"
            or key.startswith("ee.cloud.")
            or key == "ee.usage.tasks.retention"
        ):
            monkeypatch.delitem(sys.modules, key, raising=False)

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
