"""Regression tests for OME-2632: agentcc-settled-entries-publish missing module."""

from __future__ import annotations

import builtins
import sys
import types
from unittest.mock import patch

import pytest

from tfc.temporal.schedules import agentcc_managed


def test_publish_settled_entries_skips_cleanly_when_module_absent(monkeypatch):
    monkeypatch.delitem(sys.modules, "agentcc.services.settled_entries", raising=False)
    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "agentcc.services.settled_entries":
            err = ModuleNotFoundError(
                "No module named 'agentcc.services.settled_entries'"
            )
            err.name = "agentcc.services.settled_entries"
            raise err
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with patch.object(agentcc_managed.logger, "warning") as warn:
        result = agentcc_managed.publish_settled_entries_backlog_activity()

    assert result == {}
    warn.assert_called_once_with(
        "managed_ledger_schedule_skipped",
        dependency="agentcc.services.settled_entries",
        reason="ledger_dependency_unavailable",
    )


def test_publish_settled_entries_reraises_unrelated_import_error(monkeypatch):
    monkeypatch.delitem(sys.modules, "agentcc.services.settled_entries", raising=False)
    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "agentcc.services.settled_entries":
            err = ModuleNotFoundError("No module named 'broken_third_party_dep'")
            err.name = "broken_third_party_dep"
            raise err
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(ModuleNotFoundError, match="broken_third_party_dep"):
        agentcc_managed.publish_settled_entries_backlog_activity()


def test_publish_settled_entries_delegates_and_handles_ledger_unavailable(monkeypatch):
    class FakeLedgerUnavailable(Exception):
        pass

    mod = types.ModuleType("agentcc.services.settled_entries")
    mod.LedgerUnavailable = FakeLedgerUnavailable
    mod.publish_backlogs = lambda: {"published": 7}
    monkeypatch.setitem(sys.modules, "agentcc.services.settled_entries", mod)

    assert agentcc_managed.publish_settled_entries_backlog_activity() == {
        "published": 7
    }

    def raise_unavailable():
        raise FakeLedgerUnavailable("ledger off")

    mod.publish_backlogs = raise_unavailable
    with patch.object(agentcc_managed.logger, "warning") as warn:
        assert agentcc_managed.publish_settled_entries_backlog_activity() == {}
    warn.assert_called_once_with(
        "managed_ledger_schedule_skipped",
        dependency="ee.usage.services.managed_credits",
        reason="ledger_dependency_unavailable",
    )


def test_build_schedules_omits_settled_entries_when_unshipped(monkeypatch):
    monkeypatch.setattr(
        agentcc_managed,
        "_module_available",
        lambda name: name != "agentcc.services.settled_entries",
    )
    ids = [s.schedule_id for s in agentcc_managed.build_agentcc_managed_schedules()]
    assert "agentcc-settled-entries-publish" not in ids
    assert "agentcc-managed-settlement-drain" in ids


def test_build_schedules_includes_settled_entries_when_shipped(monkeypatch):
    monkeypatch.setattr(agentcc_managed, "_module_available", lambda _name: True)
    ids = [s.schedule_id for s in agentcc_managed.build_agentcc_managed_schedules()]
    assert "agentcc-settled-entries-publish" in ids
