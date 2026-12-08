"""manage.py trajectory_store_gate: the collectors' dedup gate key is set only
while the app read state is READY (a fake Redis and a scripted read state)."""

from __future__ import annotations

import io
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.core.management import CommandError, call_command

from tracer.management.commands import trajectory_store_gate
from tracer.services.clickhouse.v2 import trajectory_hydration
from tracer.services.clickhouse.v2.trajectory_hydration import (
    ReadStateProbe,
    TrajectoryHydrationUnavailable,
    TrajectoryReadState,
)
from tracer.tests.trajectory_read_state_support import (
    _column_row,
    install_default_schema_probe,
)

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]
GATE_KEY = "fi:trajectory:dedup_allowed"


REDIS_PASSWORD = "gate-test-secret"
REDIS_LINE = (
    "redis=redis.internal:6380 db=0 (must be the collectors' FI_AUTH_REDIS_ADDR)"
)


class _FakeRedis:
    """The calls the command makes, over a dict; records every write. The
    pool carries what ``open_seen_redis`` sets: the REDIS_URL host, its
    credentials and the forced database."""

    def __init__(self, keys: dict[str, str] | None = None):
        self.keys = dict(keys or {})
        self.writes: list[tuple] = []
        self.closed = False
        self.connection_pool = SimpleNamespace(
            connection_kwargs={
                "host": "redis.internal",
                "port": 6380,
                "username": "gate-user",
                "password": REDIS_PASSWORD,
                "db": 0,
            }
        )

    def exists(self, *names):
        return sum(1 for name in names if name in self.keys)

    def set(self, name, value, *args, **kwargs):
        self.writes.append((name, value, args, kwargs))
        self.keys[name] = value
        return True

    def close(self):
        self.closed = True


@pytest.fixture
def fake_redis(monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(trajectory_store_gate, "open_seen_redis", lambda: fake)
    return fake


@pytest.fixture(autouse=True)
def _fresh_read_state():
    trajectory_hydration.reset_read_state_cache()
    yield
    trajectory_hydration.reset_read_state_cache()


def _read_state(monkeypatch, *, state=None, error=None):
    def probe_read_state(source=None):
        if error is not None:
            raise error
        return state

    monkeypatch.setattr(trajectory_hydration, "probe_read_state", probe_read_state)


def _run(*args) -> str:
    out = io.StringIO()
    call_command("trajectory_store_gate", *args, stdout=out, stderr=io.StringIO())
    return out.getvalue()


def test_gate_key_is_the_collectors_key():
    gate = (REPO_ROOT / "fi-collector/pkg/trajectory/gate.go").read_text()
    declared = re.search(r'DefaultGateKey\s*=\s*"([^"]+)"', gate)
    assert declared and declared.group(1) == trajectory_store_gate.GATE_KEY
    assert trajectory_store_gate.GATE_KEY == GATE_KEY
    # The collector config names this command as the way to set it.
    collector = (REPO_ROOT / "fi-collector/config/collector.yaml").read_text()
    assert GATE_KEY in collector
    assert "trajectory_store_gate --open" in collector


def test_open_sets_the_key_only_at_ready(monkeypatch, fake_redis):
    _read_state(monkeypatch, state=TrajectoryReadState.READY)
    out = _run("--open")

    assert fake_redis.keys == {GATE_KEY: "1"}
    # Presence is what the gate reads: no expiry, no other key.
    assert fake_redis.writes == [(GATE_KEY, "1", (), {})]
    assert fake_redis.closed
    assert "key set" in out and "ready" in out


@pytest.mark.parametrize(
    ("state", "error"),
    [
        (TrajectoryReadState.NOT_READY, None),
        (TrajectoryReadState.KILLED, None),
        (None, TrajectoryHydrationUnavailable("read_state_probe_failed")),
        (None, TrajectoryHydrationUnavailable("trajectory_schema_partial_with_items")),
    ],
)
def test_open_refuses_unless_ready(monkeypatch, fake_redis, state, error):
    _read_state(monkeypatch, state=state, error=error)
    with pytest.raises(CommandError) as exc:
        _run("--open")

    assert fake_redis.writes == []
    assert GATE_KEY not in fake_redis.keys
    assert fake_redis.closed
    assert (state.value if state else error.code) in str(exc.value)


def test_a_refused_open_leaves_an_existing_key_as_it_is(monkeypatch, fake_redis):
    fake_redis.keys[GATE_KEY] = "1"
    _read_state(monkeypatch, state=TrajectoryReadState.NOT_READY)
    with pytest.raises(CommandError) as exc:
        _run("--open")

    assert fake_redis.keys == {GATE_KEY: "1"}
    assert fake_redis.writes == []
    assert "present" in str(exc.value)


def test_status_reports_and_changes_nothing(monkeypatch, fake_redis):
    _read_state(monkeypatch, state=TrajectoryReadState.NOT_READY)
    assert _run("--status").strip().splitlines() == [
        REDIS_LINE,
        "gate_key=absent read_state=not_ready",
    ]

    fake_redis.keys[GATE_KEY] = "1"
    _read_state(
        monkeypatch, error=TrajectoryHydrationUnavailable("read_state_probe_failed")
    )
    assert _run("--status").strip().splitlines() == [
        REDIS_LINE,
        "gate_key=present read_state=unavailable (read_state_probe_failed)",
    ]
    assert fake_redis.writes == []


@pytest.mark.parametrize("state", [TrajectoryReadState.READY, None])
def test_both_actions_name_the_redis_they_used_without_credentials(
    monkeypatch, fake_redis, state
):
    """The key lands on the REDIS_URL host, database
    FI_TRAJECTORY_SEEN_REDIS_DB; the operator compares that with the
    collectors' FI_AUTH_REDIS_ADDR. Shown on --status, on --open, and on a
    refused --open; never a username or password."""
    error = None if state else TrajectoryHydrationUnavailable("read_state_probe_failed")
    _read_state(monkeypatch, state=state, error=error)
    for args in (("--status",), ("--open",)):
        out, err = io.StringIO(), io.StringIO()
        if state is None and args == ("--open",):
            with pytest.raises(CommandError):
                call_command("trajectory_store_gate", *args, stdout=out, stderr=err)
        else:
            call_command("trajectory_store_gate", *args, stdout=out, stderr=err)
        printed = out.getvalue() + err.getvalue()
        assert out.getvalue().splitlines()[0] == REDIS_LINE
        assert REDIS_PASSWORD not in printed
        assert "gate-user" not in printed


def test_redis_target_of_a_socket_client_names_the_path():
    client = SimpleNamespace(
        connection_pool=SimpleNamespace(
            connection_kwargs={"path": "/run/redis.sock", "password": "x", "db": 2}
        )
    )
    assert trajectory_store_gate._redis_target(client) == (
        "redis=unix:/run/redis.sock db=2"
    )


def test_an_action_is_required(fake_redis):
    with pytest.raises(CommandError):
        _run()
    assert fake_redis.writes == []


def test_open_uses_the_readers_probe(monkeypatch, fake_redis, settings):
    """Through the real probe machinery: READY on a complete 040 schema; a
    true flag over a failing probe, or a schema readable only through
    hasColumnInTable, is READY for the readers but refused here."""
    settings.FI_TRAJECTORY_STORE_READ_ENABLED = None
    install_default_schema_probe(monkeypatch)
    _run("--open")
    assert fake_redis.keys == {GATE_KEY: "1"}

    fake_redis.keys.clear()
    settings.FI_TRAJECTORY_STORE_READ_ENABLED = True
    install_default_schema_probe(monkeypatch, error=ConnectionError("down"))
    assert trajectory_hydration.trajectory_read_state() is TrajectoryReadState.READY
    with pytest.raises(CommandError):
        _run("--open")

    settings.FI_TRAJECTORY_STORE_READ_ENABLED = None
    install_default_schema_probe(
        monkeypatch, system_error=PermissionError("no grant on system tables")
    )
    assert trajectory_hydration.trajectory_read_state() is TrajectoryReadState.READY
    with pytest.raises(CommandError):
        _run("--open")

    # A false flag over an empty trajectory_items is NOT_READY: refused.
    settings.FI_TRAJECTORY_STORE_READ_ENABLED = False
    install_default_schema_probe(monkeypatch, total_rows=0)
    with pytest.raises(CommandError):
        _run("--open")

    settings.FI_TRAJECTORY_STORE_READ_ENABLED = None
    settings.FI_TRAJECTORY_HYDRATION_KILL = True
    install_default_schema_probe(monkeypatch)
    with pytest.raises(CommandError) as exc:
        _run("--open")
    assert "killed" in str(exc.value)
    assert fake_redis.writes == [(GATE_KEY, "1", (), {})]


def test_open_requires_every_replica_when_a_probe_cluster_is_set(
    monkeypatch, fake_redis, settings
):
    settings.FI_TRAJECTORY_STORE_READ_ENABLED = None
    settings.FI_TRAJECTORY_READ_PROBE_CLUSTER = "cluster"
    columns = trajectory_hydration.TRAJECTORY_SPAN_COLUMNS
    replicas = {"r1": columns, "r2": columns[:4]}
    statements: list[str] = []

    def run(sql, params, names):
        statements.append(sql)
        if "clusterAllReplicas" in sql and "system.one" in sql:
            return [(host,) for host in replicas]
        if "clusterAllReplicas" in sql:
            assert params["traj_probe_cluster"] == "cluster"
            return [
                (host, *_column_row(c))
                for host, present in replicas.items()
                for c in present
            ]
        if "currentDatabase() AS database" in sql:
            return [("db",)]
        if "system.columns" in sql:
            return [_column_row(c) for c in columns]
        return [(0,)]

    probe = ReadStateProbe(trajectory_hydration.DEFAULT_PROBE_ENDPOINT, run)
    monkeypatch.setattr(trajectory_hydration, "_default_probe", lambda: probe)

    # r2 lags: the readers would be NOT_READY there, so the gate stays shut.
    with pytest.raises(CommandError) as exc:
        _run("--open")
    assert "not_ready" in str(exc.value)
    assert any("clusterAllReplicas" in s for s in statements)
    assert fake_redis.writes == []

    replicas["r2"] = columns
    _run("--open")
    assert fake_redis.keys == {GATE_KEY: "1"}


def test_the_command_writes_only_the_gate_key():
    source = (
        REPO_ROOT / "futureagi/tracer/management/commands/trajectory_store_gate.py"
    ).read_text()
    # No delete, expiry or ClickHouse statement: one SET of one key.
    assert ".set(GATE_KEY, GATE_VALUE)" in source
    for forbidden in (".delete(", ".unlink(", ".expire(", "execute_ch_query", "ALTER"):
        assert forbidden not in source
