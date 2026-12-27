"""manage.py ch25_remove_pg --execute: a drop that fails is never a success."""

from __future__ import annotations

from io import StringIO

import pytest
from django.core.management import call_command

from tracer.management.commands.ch25_remove_pg import Command
from tracer.services.clickhouse import client as ch_client
from tracer.services.clickhouse.schema import get_legacy_chain_drop_statements

pytestmark = pytest.mark.unit

CHAIN = [name for name, _ in get_legacy_chain_drop_statements()]


class FakeCH:
    """Records the objects dropped; refuses the one named ``failing``."""

    def __init__(self, failing=None):
        self.failing = failing
        self.dropped: list[str] = []

    def execute(self, statement):
        name = statement.split()[-1]
        if name == self.failing:
            raise RuntimeError("not enough privileges")
        self.dropped.append(name)


@pytest.fixture(autouse=True)
def gates_pass(monkeypatch):
    monkeypatch.setattr(Command, "_gate_doctor", lambda self, opts: True)
    monkeypatch.setattr(Command, "_gate_recency", lambda self, opts: True)


def _execute(out):
    call_command("ch25_remove_pg", "--execute", "--yes", stdout=out)


def test_all_objects_dropped_reports_success(monkeypatch):
    ch = FakeCH()
    monkeypatch.setattr(ch_client, "get_clickhouse_client", lambda: ch)
    out = StringIO()
    _execute(out)
    assert ch.dropped == CHAIN
    assert "Reversible cutover done" in out.getvalue()


def test_a_failed_drop_stops_and_exits_with_what_remains(monkeypatch):
    ch = FakeCH(failing="spans_mv")
    monkeypatch.setattr(ch_client, "get_clickhouse_client", lambda: ch)
    out = StringIO()
    with pytest.raises(SystemExit) as stopped:
        _execute(out)

    # A message is a non-zero exit. It names the cause and every object left.
    message = str(stopped.value)
    assert "not enough privileges" in message
    left = CHAIN[CHAIN.index("spans_mv") :]
    assert f"Still to drop: {', '.join(left)}\n" in message
    # Nothing after the failure is dropped, so no view loses its target table.
    assert ch.dropped == CHAIN[: CHAIN.index("spans_mv")]
    assert "Reversible cutover done" not in out.getvalue()


def test_an_unreachable_clickhouse_exits_without_success(monkeypatch):
    def unreachable():
        raise ConnectionError("ClickHouse unreachable")

    monkeypatch.setattr(ch_client, "get_clickhouse_client", unreachable)
    out = StringIO()
    with pytest.raises(SystemExit) as stopped:
        _execute(out)
    assert f"Still to drop: {', '.join(CHAIN)}\n" in str(stopped.value)
    assert "Reversible cutover done" not in out.getvalue()
