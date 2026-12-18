"""Offline unit tests for tfc.migration_bridge.SkipDatabaseIfLegacyApplied."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest import mock

from django.db import migrations
from django.db.migrations.state import ProjectState

from tfc.migration_bridge import LEGACY_APPLIED_NAMES, SkipDatabaseIfLegacyApplied

REPO_ROOT = Path(__file__).resolve().parents[3]


class _RecordingOp(migrations.operations.base.Operation):
    def __init__(
        self,
        label: str,
        *,
        reversible: bool = True,
        reduces_to_sql: bool = True,
        atomic: bool = True,
    ):
        self.label = label
        self._reversible = reversible
        self._reduces_to_sql = reduces_to_sql
        self._atomic = atomic
        self.calls: list[tuple[str, str]] = []

    @property
    def reversible(self):
        return self._reversible

    @property
    def reduces_to_sql(self):
        return self._reduces_to_sql

    @property
    def atomic(self):
        return self._atomic

    def state_forwards(self, app_label, state):
        self.calls.append(("state_forwards", app_label))

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        self.calls.append(("database_forwards", app_label))

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        self.calls.append(("database_backwards", app_label))

    def describe(self):
        return f"Recording {self.label}"


def test_legacy_applied_names_structure():
    assert LEGACY_APPLIED_NAMES
    for new_key, legacy_key in LEGACY_APPLIED_NAMES.items():
        assert isinstance(new_key, tuple) and len(new_key) == 2
        assert isinstance(legacy_key, tuple) and len(legacy_key) == 2
        assert new_key[0] == legacy_key[0]
        assert new_key[1] != legacy_key[1]


def test_skip_database_if_legacy_applied_properties_and_deconstruct():
    op1 = _RecordingOp("one", reversible=True, reduces_to_sql=True, atomic=False)
    wrapped = SkipDatabaseIfLegacyApplied(("prism", "0075_dispatch_claim"), [op1])
    assert wrapped.reversible is True
    assert wrapped.reduces_to_sql is True
    assert wrapped.atomic is False
    assert wrapped.reduce(op1, "prism") is False
    assert "prism.0075_dispatch_claim" in wrapped.describe()

    name, args, kwargs = wrapped.deconstruct()
    assert name == "SkipDatabaseIfLegacyApplied"
    assert args == []
    assert kwargs == {"legacy": ("prism", "0075_dispatch_claim"), "operations": [op1]}

    op2 = _RecordingOp("two", reversible=False, reduces_to_sql=False, atomic=True)
    multi = SkipDatabaseIfLegacyApplied(("prism", "0075_dispatch_claim"), [op1, op2])
    assert multi.reversible is False
    assert multi.reduces_to_sql is False
    assert multi.atomic is False


def test_forwards_and_backwards_skip_db_when_legacy_row_exists():
    op = _RecordingOp("add")
    wrapped = SkipDatabaseIfLegacyApplied(("prism", "0075_dispatch_claim"), [op])
    state = ProjectState()
    wrapped.state_forwards("prism", state)
    assert op.calls == [("state_forwards", "prism")]

    schema_editor = mock.MagicMock()
    with mock.patch.object(wrapped, "_legacy_applied", return_value=True):
        wrapped.database_forwards("prism", schema_editor, state, state)
        wrapped.database_backwards("prism", schema_editor, state, state)
    assert op.calls == [("state_forwards", "prism")]


def test_forwards_and_backwards_run_db_when_legacy_row_absent():
    op1 = _RecordingOp("first")
    op2 = _RecordingOp("second")
    wrapped = SkipDatabaseIfLegacyApplied(("prism", "0075_dispatch_claim"), [op1, op2])
    schema_editor = mock.MagicMock()
    from_state = ProjectState()
    to_state = ProjectState()
    with mock.patch.object(wrapped, "_legacy_applied", return_value=False):
        wrapped.database_forwards("prism", schema_editor, from_state, to_state)
        assert ("database_forwards", "prism") in op1.calls
        assert ("database_forwards", "prism") in op2.calls

        order: list[str] = []
        op1.database_backwards = lambda *a: order.append("first")
        op2.database_backwards = lambda *a: order.append("second")
        wrapped.database_backwards("prism", schema_editor, from_state, to_state)
        assert order == ["second", "first"]


def test_check_update_safety_unwraps_exact_bridge_type():
    scripts_dir = str(REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import check_update_safety

    inner = migrations.RunSQL("SELECT 1;", reverse_sql=migrations.RunSQL.noop)
    wrapped = SkipDatabaseIfLegacyApplied(("prism", "0075_dispatch_claim"), [inner])
    state = ProjectState()
    registry = {"schema_version": 1, "postgres": [], "clickhouse": []}
    assert check_update_safety.operation_risks(
        wrapped, "prism", state, registry
    ) == check_update_safety.operation_risks(inner, "prism", state, registry)
