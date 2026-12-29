import builtins
import sys
from types import ModuleType
from unittest.mock import MagicMock

import pytest

from tfc.temporal.schedules import retention

_RETENTION_MODULE = "ee.usage.tasks.retention"
# The same module by its own name.
_CLOUD_RETENTION_MODULE = "ee.cloud.tasks.retention"


@pytest.mark.parametrize(
    ("activity", "event"),
    [
        (
            retention.soft_delete_expired_data_activity,
            "soft_delete_activity_skipped",
        ),
        (
            retention.hard_delete_expired_data_activity,
            "hard_delete_activity_skipped",
        ),
    ],
)
def test_retention_activity_skips_when_dependency_is_unavailable(
    monkeypatch, activity, event
):
    real_import = builtins.__import__

    def import_without_retention(name, *args, **kwargs):
        if name == _RETENTION_MODULE:
            raise ImportError("retention dependency unavailable")
        return real_import(name, *args, **kwargs)

    logger = MagicMock()
    monkeypatch.setattr(builtins, "__import__", import_without_retention)
    monkeypatch.setattr(retention, "logger", logger)

    assert activity._original_func() == {}
    logger.warning.assert_called_once_with(
        event,
        dependency=_RETENTION_MODULE,
        reason="retention_dependency_unavailable",
        detail=(
            "Trace and plan-window retention deletion did not run: this build has "
            "no optional retention package. Other daily jobs apply the retention "
            "windows an organization chose for eval results, simulation recordings "
            "and gateway logs."
        ),
    )


@pytest.mark.parametrize(
    ("activity", "callable_name", "result"),
    [
        (
            retention.soft_delete_expired_data_activity,
            "soft_delete_expired_data",
            {"org-1": {"spans": 2, "traces": 1}},
        ),
        (
            retention.hard_delete_expired_data_activity,
            "hard_delete_expired_data",
            {"spans": 3, "traces": 1},
        ),
    ],
)
def test_retention_activity_invokes_available_dependency(
    monkeypatch, settings, activity, callable_name, result
):
    settings.RETENTION_DELETES_DATA = True
    real_import = builtins.__import__
    retention_callable = MagicMock(return_value=result)
    retention_module = ModuleType(_RETENTION_MODULE)
    setattr(retention_module, callable_name, retention_callable)

    def import_with_retention(name, *args, **kwargs):
        if name == _RETENTION_MODULE:
            return retention_module
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_with_retention)

    assert activity._original_func() == result
    retention_callable.assert_called_once_with()


@pytest.fixture
def cloud_job(monkeypatch):
    """The functions of the optional package the nightly job may call."""
    hide = MagicMock(return_value={"org-1": {"gateway_logs": 50}})
    start_windows = MagicMock(return_value=1)
    tasks = ModuleType(_RETENTION_MODULE)
    monkeypatch.setattr(tasks, "soft_delete_expired_data", hide, raising=False)
    views = ModuleType("ee.cloud.billing.billing_v2_views")
    monkeypatch.setattr(
        views, "promote_due_retention_changes", start_windows, raising=False
    )
    # Stubbed too: with the package installed and already imported, the job would
    # call the real function.
    entitlements = ModuleType("ee.cloud.billing.entitlements_v2")
    monkeypatch.setattr(
        entitlements, "end_due_single_sign_on", MagicMock(), raising=False
    )
    for module in (tasks, views, entitlements):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setitem(sys.modules, _CLOUD_RETENTION_MODULE, tasks)
    for parent in ("ee.cloud", "ee.cloud.billing"):
        monkeypatch.setitem(sys.modules, parent, ModuleType(parent))
    monkeypatch.setattr(retention, "logger", MagicMock())
    return hide, start_windows


@pytest.mark.parametrize("switch", [None, False], ids=["not set", "off"])
def test_expired_data_stays_visible_until_deletion_is_on(cloud_job, settings, switch):
    settings.RETENTION_DELETES_DATA = switch
    hide, start_windows = cloud_job

    assert retention.soft_delete_expired_data_activity._original_func() == {}

    hide.assert_not_called()
    # Storage is charged by the window in force: a shorter one still starts.
    start_windows.assert_called_once_with()
    (event,), fields = retention.logger.info.call_args
    assert event == "soft_delete_activity_skipped"
    assert fields["reason"] == "retention_deletes_data_not_on"


@pytest.mark.parametrize("switch", [None, False], ids=["not set", "off"])
@pytest.mark.parametrize("counts_only", [True, False], ids=["count", "hide"])
def test_a_run_that_only_counts_needs_no_switch(
    cloud_job, monkeypatch, settings, switch, counts_only
):
    settings.RETENTION_DELETES_DATA = switch
    hide, start_windows = cloud_job
    hide.return_value = {}
    monkeypatch.setattr(
        sys.modules[_CLOUD_RETENTION_MODULE],
        "_retention_dry_run_enabled",
        lambda: counts_only,
        raising=False,
    )

    assert retention.soft_delete_expired_data_activity._original_func() == {}

    # A count changes nothing, so it starts no window either.
    assert hide.called is counts_only
    assert start_windows.called is not counts_only


def test_a_window_that_cannot_start_does_not_fail_the_night(cloud_job, settings):
    settings.RETENTION_DELETES_DATA = None
    _hide, start_windows = cloud_job
    start_windows.side_effect = RuntimeError("not now")

    assert retention.soft_delete_expired_data_activity._original_func() == {}
    retention.logger.exception.assert_called_once_with("retention_due_windows_failed")


def test_unset_switch_still_ends_due_single_sign_on(cloud_job, monkeypatch, settings):
    settings.RETENTION_DELETES_DATA = None
    _hide, _start_windows = cloud_job
    end_single_sign_on = MagicMock()
    entitlements = ModuleType("ee.cloud.billing.entitlements_v2")
    entitlements.end_due_single_sign_on = end_single_sign_on
    monkeypatch.setitem(sys.modules, entitlements.__name__, entitlements)

    retention._start_due_retention_windows()

    end_single_sign_on.assert_called_once_with()


def test_the_job_starts_the_windows_itself_when_deletion_is_on(cloud_job, settings):
    settings.RETENTION_DELETES_DATA = True
    hide, start_windows = cloud_job

    assert retention.soft_delete_expired_data_activity._original_func() == {
        "org-1": {"gateway_logs": 50}
    }
    hide.assert_called_once_with()
    start_windows.assert_not_called()
