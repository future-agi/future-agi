"""``trajectory_audit --project``: the full-history audit of one project.

The live tests use a private ClickHouse 25.3 database with 002, 024 and 040
applied, like the reference audit tests, and run through the real
``open_project_executor``: its client is pointed at that database, so every
statement carries the project settings as it would in production, and each
statement is recorded with the settings sent. The other tests serve the same
executor from a fake ClickHouse client, so the settings are checked there too.
"""

from __future__ import annotations

import io
import json
import logging
import os
import uuid
from datetime import date

import pytest
from clickhouse_driver.errors import ErrorCodes, NetworkError, ServerException
from django.core.management import CommandError, call_command
from django.test import override_settings

from conftest import (
    _ch_test_native_client,
    _ch_test_native_port,
    _ch_test_owned_database,
)
from tracer.services.clickhouse.v2 import trajectory_lifecycle as lifecycle
from tracer.services.clickhouse.v2.trajectory_hydration import TRAJECTORY_SPAN_COLUMNS
from tracer.tests.test_trajectory_lifecycle_ch25 import (
    CI_CLUSTER,
    DAY_US,
    HOUR_US,
    PRE040_FILES,
    Store,
    _assert_select_only,
    _cluster_hosts,
    _create_replicated_tables,
    _h,
    _store,
)

GIB = 1024**3
# What open_project_executor must send with every statement.
PROJECT_SETTINGS = {
    "readonly": 2,
    "log_queries": 0,
    "log_comment": "trajectory_audit_project",
    "use_query_cache": 0,
    "max_execution_time": 300,
    "max_memory_usage": 4 * GIB,
    "max_bytes_to_read": 20 * GIB,
    "final": 0,
    "optimize_use_projections": 0,
    "apply_deleted_mask": 0,
}
# What every statement on a data table must also carry in its own text.
READ_CLAUSES = ("final = 0", "optimize_use_projections = 0", "apply_deleted_mask = 0")
PROJECT_FILTER = "project_id = toUUID(%(project)s)"
USAGE_REFUSED = {"mode": "project", "reason": "invalid_arguments", "status": "refused"}
READONLY_CODE = getattr(ErrorCodes, "READONLY", 164)
SERVER_CLOCK = "SELECT toUnixTimestamp64Micro(now64(6, 'UTC'))"
# Statements that name no project and read no system table.
NO_PROJECT_STATEMENTS = ("SELECT currentDatabase()", SERVER_CLOCK)
# The driver logger that writes each statement, with its values, at DEBUG.
DRIVER_LOG = logging.getLogger("clickhouse_driver.connection")
SETTLE_US = int(lifecycle.AUDIT_SETTLE.total_seconds() * 1_000_000)


def _refuse(what):
    def refuse(*args, **kwargs):
        raise AssertionError(f"trajectory_audit --project opened {what}")

    return refuse


def _refuse_redis(monkeypatch):
    import redis

    from tracer.services import trajectory_seen_contract

    refuse = _refuse("a Redis connection")
    monkeypatch.setattr(redis.Redis, "from_url", refuse)
    monkeypatch.setattr(redis, "from_url", refuse)
    monkeypatch.setattr(trajectory_seen_contract, "open_seen_redis", refuse)


def _audit_project(project, *args):
    """``(exit code, report)`` of ``trajectory_audit --project <project>``.

    Also asserts that the project id is in neither the output nor the error.
    """
    out, err = io.StringIO(), io.StringIO()
    code, message = 0, ""
    try:
        call_command(
            "trajectory_audit", "--project", project, *args, stdout=out, stderr=err
        )
    except CommandError as exc:
        code, message = exc.returncode, str(exc)
    for text in (out.getvalue(), err.getvalue(), message):
        assert project.lower() not in text.lower()
    return code, json.loads(out.getvalue())


def _check_sent(calls, project, *, replicated=False):
    """Check every recorded ``(statement, params, settings)``.

    Each is a SELECT sent with PROJECT_SETTINGS. Each one on a data table
    filters on ``project``, carries READ_CLAUSES and, on replicated tables,
    reads every replica.
    """
    assert calls
    _assert_select_only([sql for sql, _params, _settings in calls])
    for sql, params, settings in calls:
        assert settings is not None, sql
        assert settings.items() >= PROJECT_SETTINGS.items(), sql
        if "%(project)s" not in sql:
            assert "FROM system." in sql or sql in NO_PROJECT_STATEMENTS, sql
            continue
        assert PROJECT_FILTER in sql and params["project"] == project, sql
        assert all(clause in sql for clause in READ_CLAUSES), sql
        if replicated:
            assert "clusterAllReplicas" in sql, sql
            assert "skip_unavailable_shards = 0" in sql, sql


def _days_read(calls):
    """The days whose references the run read, in order."""
    return [params["day"] for sql, params, _s in calls if "ARRAY JOIN" in sql]


# ---------------------------------------------------------------------------
# Fake ClickHouse, served below the real project executor
# ---------------------------------------------------------------------------


class Clock:
    """A clock that the fake ClickHouse moves forward."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class FakeProject:
    """A fake single-node ClickHouse holding one project's rows.

    ``spans`` is ``(rows, items_v1 rows, is_deleted rows)``; ``windows`` are
    ``(day, span rows, items_v1 rows)``; ``refs`` maps a day to its grouped
    ``(scope, hash, newest created_at[, oldest created_at])`` keys, the oldest
    being the newest when left out; ``items`` are ``(scope, hash, newest
    persisted_at)``. ``now_us`` is the server clock, far after every
    ``created_at`` the tests use unless they set it. ``fail`` is raised by the
    first statement whose text holds ``fail_on``.
    """

    def __init__(
        self,
        *,
        present=True,
        distributed=False,
        spans=(0, 0, 0),
        windows=(),
        refs=None,
        items=(),
        item_rows=0,
        item_keys=0,
        traces=None,
        fail=None,
        fail_on="%(project)s",
        on_refs=None,
        now_us=10**15,
    ):
        self.present = present
        self.distributed = distributed
        self.now_us = now_us
        self.spans = spans
        self.windows = list(windows)
        self.refs = refs or {}
        self.items = list(items)
        self.item_rows = item_rows
        self.item_keys = item_keys
        self.traces = traces
        self.fail = fail
        self.fail_on = fail_on
        self.on_refs = on_refs
        self.calls = []
        self.closed = False

    def execute(self, sql, params=None, settings=None):
        params = dict(params or {})
        self.calls.append((sql, params, settings))
        if self.fail is not None and self.fail_on in sql:
            raise self.fail
        if sql == SERVER_CLOCK:
            return [(self.now_us,)]
        if "engine = 'Distributed'" in sql:
            if self.distributed:
                return [("spans_all", "Distributed('c', 'db', 'spans', rand())")]
            return []
        if "count() FROM system.tables" in sql:
            if params.get("table") == "traces":
                return [(int(self.traces is not None),)]
            return [(int(self.present),)]
        if "FROM system.columns" in sql:
            return [(name,) for name in TRAJECTORY_SPAN_COLUMNS]
        if "name, engine FROM system.tables" in sql:
            return [
                ("spans", "ReplacingMergeTree"),
                ("trajectory_items", "ReplacingMergeTree"),
            ]
        if "countIf(is_deleted = 1)" in sql:
            return [("node-a", *self.spans)] if any(self.spans) else []
        if "AS window_day" in sql:
            return list(self.windows)
        if "ARRAY JOIN" in sql:
            if self.on_refs is not None:
                self.on_refs()
            return [
                (*row, row[2]) if len(row) == 3 else tuple(row)
                for row in self.refs.get(params["day"], ())
            ]
        if "max(persisted_at)" in sql:
            keys = set(params["keys"])
            return [row for row in self.items if (row[0], row[1]) in keys]
        if "uniqExact(" in sql:
            return [(self.item_keys,)]
        if "FROM trajectory_items" in sql:
            return [("node-a", self.item_rows)] if self.item_rows else []
        if "FROM traces" in sql:
            return [("node-a", self.traces)] if self.traces else []
        raise AssertionError(f"unexpected statement: {sql}")


def _fake_driver(monkeypatch, fake):
    """Serve the real open_project_executor from ``fake``, below the executor."""
    import clickhouse_driver

    from tracer.services.clickhouse import v2 as v2_package

    class FakeClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def execute(self, query, params=None, settings=None):
            # As the driver does at DEBUG: the statement with its values.
            DRIVER_LOG.debug("Query: %s %r", query, params)
            return fake.execute(query, params, settings)

        def disconnect(self):
            fake.closed = True

    config = {
        "host": "clickhouse.invalid",
        "tcp_port": 9000,
        "user": "audit",
        "password": "",
        "database": "db",
    }
    monkeypatch.setattr(v2_package, "get_v2_config", lambda: dict(config))
    monkeypatch.setattr(clickhouse_driver, "Client", FakeClient)
    monkeypatch.setattr(lifecycle, "open_executor", _refuse("the default executor"))


def test_project_mode_sends_selects_with_the_project_settings(monkeypatch):
    """SELECT only, the project settings on every statement, the project
    filter on every statement on a data table, and no Redis connection."""
    _refuse_redis(monkeypatch)
    pid, day = str(uuid.uuid4()), date(2026, 12, 1)
    fake = FakeProject(
        spans=(2, 1, 0),
        windows=[(day, 2, 1)],
        refs={day: [("sess", "k1", 10)]},
        items=[("sess", "k1", 10)],
        item_rows=1,
        item_keys=1,
        traces=3,
    )
    _fake_driver(monkeypatch, fake)
    # Upper case on the command line, lower-case dashed form in every statement.
    code, report = _audit_project(pid.upper())
    assert code == 0, report
    assert report["status"] == "ok" and report["complete"] is True
    assert report["trace_rows_max_replica"] == 3
    _check_sent(fake.calls, pid)
    reads = [sql for sql, _params, _settings in fake.calls if "%(project)s" in sql]
    # Span, item, key and trace counts; the windows; one day; one lookup.
    assert len(reads) == 7
    assert fake.closed


def test_default_mode_output_is_unchanged(monkeypatch):
    """Without --project the command never opens the project executor and
    prints exactly what it printed before."""
    monkeypatch.setattr(lifecycle, "open_project_executor", _refuse("ClickHouse"))
    statements: list[str] = []

    def execute(sql, params=None):
        statements.append(sql)
        if "count() FROM system.tables" in sql:
            return [(0,)]
        raise AssertionError(f"unexpected statement: {sql}")

    monkeypatch.setattr(lifecycle, "open_executor", lambda: (execute, lambda: None))
    out = io.StringIO()
    call_command("trajectory_audit", stdout=out)
    assert out.getvalue() == '{"status": "absent"}\n'
    assert len(statements) == 1


def test_default_mode_skips_a_bare_project_prefix(monkeypatch):
    """The default audit skips a ``p:`` ref with an empty hash, as a tool ref
    or as a shape, as the project audit and readers skip an empty hash. A
    ``p:`` ref with a hash still maps to the project scope, and the output
    keeps its form."""
    monkeypatch.setattr(lifecycle, "open_project_executor", _refuse("ClickHouse"))
    pid, key, tool = str(uuid.uuid4()), uuid.uuid4().hex, uuid.uuid4().hex
    created = 10**15
    # One span in bucket 0, as the span read returns it: an input ref, a
    # prefixed and a bare tool ref, no input shape and a bare output shape.
    span = (pid, "sess", created, [key, "p:" + tool, "p:", "", "p:"])
    items = [
        (pid, "sess", key, created - HOUR_US),
        (pid, "__project__", tool, created - HOUR_US),
    ]

    def execute(sql, params=None):
        if "engine = 'Distributed'" in sql:
            return []
        if "count() FROM system.tables" in sql:
            return [(1,)]
        if "FROM system.columns" in sql:
            return [(name,) for name in TRAJECTORY_SPAN_COLUMNS]
        if "name, engine FROM system.tables" in sql:
            return [
                ("spans", "ReplacingMergeTree"),
                ("trajectory_items", "ReplacingMergeTree"),
            ]
        if sql == SERVER_CLOCK:
            return [(created + DAY_US,)]
        if "FROM spans" in sql:
            return [span] if params["bucket"] == 0 else []
        if "FROM trajectory_items" in sql:
            return list(items)
        raise AssertionError(f"unexpected statement: {sql}")

    monkeypatch.setattr(lifecycle, "open_executor", lambda: (execute, lambda: None))
    out = io.StringIO()
    call_command("trajectory_audit", stdout=out)
    assert out.getvalue() == (
        '{"buckets": 32, "missing": 0, "references": 2, "spans_sampled": 1, '
        '"stale": 0, "status": "ok", "violations": 0}\n'
    )


def test_trajectory_audit_stays_in_the_startup_safe_set(monkeypatch):
    from model_hub.apps import (
        OPERATOR_STARTUP_MUTATION_COMMANDS,
        STARTUP_SAFE_MANAGEMENT_COMMANDS,
        guarded_management_command,
    )

    assert "trajectory_audit" in STARTUP_SAFE_MANAGEMENT_COMMANDS
    assert "trajectory_audit" not in OPERATOR_STARTUP_MUTATION_COMMANDS
    monkeypatch.setenv("SERVICE_TYPE", "backend")
    argv = ["manage.py", "trajectory_audit", "--project", str(uuid.uuid4())]
    assert guarded_management_command(argv) is None
    assert guarded_management_command([*argv, "--max-spans", "10"]) is None


def test_project_mode_has_no_fast_or_execute_option(monkeypatch):
    """The audit only reads: it has no --fast and no --execute option, and an
    unknown option is refused before any ClickHouse client opens."""
    from tracer.management.commands.trajectory_audit import Command

    monkeypatch.setattr(lifecycle, "open_project_executor", _refuse("ClickHouse"))
    monkeypatch.setattr(lifecycle, "open_executor", _refuse("ClickHouse"))
    pid = str(uuid.uuid4())
    for option in ("--fast", "--execute"):
        with pytest.raises(CommandError, match=option) as refused:
            call_command(
                "trajectory_audit", "--project", pid, option, stdout=io.StringIO()
            )
        assert pid not in str(refused.value)
    parser = Command().create_parser("manage.py", "trajectory_audit")
    options = {flag for action in parser._actions for flag in action.option_strings}
    assert {"--since", "--project", "--max-spans"} <= options
    assert not {"--fast", "--execute", "--plan"} & options


def test_span_cap_stops_the_run_as_partial_or_violations(monkeypatch):
    """--max-spans is reached before every day was read: ``partial`` (exit 3)
    with no violation so far, ``violations`` (exit 1) with one."""
    pid = str(uuid.uuid4())
    newer, older = date(2026, 12, 2), date(2026, 12, 1)
    windows = [(newer, 5, 5), (older, 5, 5)]
    refs = {newer: [("s", "a", 10)], older: [("s", "b", 10)]}
    clean = FakeProject(
        spans=(10, 10, 0),
        windows=windows,
        refs=refs,
        items=[("s", "a", 10), ("s", "b", 10)],
    )
    _fake_driver(monkeypatch, clean)
    code, report = _audit_project(pid, "--max-spans", "6")
    assert code == 3, report
    assert report["status"] == "partial" and report["complete"] is False
    assert (report["windows_total"], report["windows_read"]) == (2, 1)
    assert _days_read(clean.calls) == [newer]

    found = FakeProject(
        spans=(10, 10, 0),
        windows=windows,
        refs=refs,
        items=[("s", "b", 10)],
    )
    _fake_driver(monkeypatch, found)
    code, report = _audit_project(pid, "--max-spans", "6")
    assert code == 1, report
    assert report["status"] == "violations" and report["complete"] is False
    assert (report["missing"], report["windows_read"]) == (1, 1)
    assert _days_read(found.calls) == [newer]


def test_run_budget_stops_the_run_as_partial():
    """The run time budget runs out while the second day is read: that day is
    not counted, and the run is ``partial``."""
    clock = Clock()
    newer, older = date(2026, 12, 2), date(2026, 12, 1)

    def slow_day():
        clock.now += 3000

    fake = FakeProject(
        spans=(2, 2, 0),
        # Out of order on purpose: the audit reads newest first.
        windows=[(older, 1, 1), (newer, 1, 1)],
        refs={newer: [("s", "a", 10)], older: [("s", "b", 10)]},
        items=[("s", "a", 10), ("s", "b", 10)],
        on_refs=slow_day,
    )
    report = lifecycle.run_project_audit(
        str(uuid.uuid4()), execute=fake.execute, clock=clock
    )
    assert report["status"] == "partial" and report["complete"] is False
    assert (report["windows_total"], report["windows_read"]) == (2, 1)
    assert report["reference_keys"] == 1
    assert _days_read(fake.calls) == [newer, older]
    assert report["elapsed_s"] == 6000.0


def test_spent_run_budget_exits_3_before_any_day(monkeypatch):
    day = date(2026, 12, 1)
    fake = FakeProject(
        spans=(1, 1, 0), windows=[(day, 1, 1)], refs={day: [("s", "a", 10)]}
    )
    monkeypatch.setattr(lifecycle, "PROJECT_RUN_BUDGET_S", 0)
    _fake_driver(monkeypatch, fake)
    code, report = _audit_project(str(uuid.uuid4()))
    assert code == 3 and report["status"] == "partial", report
    assert (report["windows_total"], report["windows_read"]) == (1, 0)
    assert _days_read(fake.calls) == []


def test_windows_are_the_populated_days_only(monkeypatch):
    """A span stored with a zero start time adds one window (1970-01-01), not
    one per calendar day since then. Days run newest first, and a day without
    an ``items_v1`` span needs no read."""
    epoch, inline_only, today = date(1970, 1, 1), date(2026, 6, 1), date(2026, 12, 8)
    fake = FakeProject(
        spans=(4, 2, 0),
        windows=[(epoch, 1, 1), (inline_only, 2, 0), (today, 1, 1)],
        refs={epoch: [("s", "a", 10)], today: [("s", "b", 10)]},
        items=[("s", "a", 10), ("s", "b", 10)],
    )
    _fake_driver(monkeypatch, fake)
    code, report = _audit_project(str(uuid.uuid4()))
    assert code == 0, report
    assert (report["windows_total"], report["windows_read"]) == (3, 3)
    assert _days_read(fake.calls) == [today, epoch]
    windows = [sql for sql, _params, _s in fake.calls if "AS window_day" in sql]
    assert len(windows) == 1 and "GROUP BY window_day" in windows[0]
    assert not [sql for sql, _params, _s in fake.calls if "min(toDate" in sql]


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (ErrorCodes.TIMEOUT_EXCEEDED, "clickhouse_limit"),
        (ErrorCodes.MEMORY_LIMIT_EXCEEDED, "clickhouse_limit"),
        (ErrorCodes.TOO_MANY_BYTES, "clickhouse_limit"),
        (READONLY_CODE, "readonly_refused"),
        (ErrorCodes.UNKNOWN_IDENTIFIER, "clickhouse_error"),
        (None, "clickhouse_error"),
    ],
)
def test_clickhouse_failure_exits_4_without_its_text(
    monkeypatch, caplog, capsys, code, reason
):
    """A ClickHouse error whose text holds the project id and a sentinel:
    ``error`` with a stable reason, exit 4, and neither value anywhere."""
    pid = str(uuid.uuid4())
    sentinel = f"sentinel-{uuid.uuid4().hex}"
    text = f"failed near project_id = '{pid}' {sentinel}"
    error = NetworkError(text) if code is None else ServerException(text, code=code)
    caplog.set_level(logging.DEBUG)
    _fake_driver(monkeypatch, FakeProject(spans=(1, 1, 0), fail=error))
    out, err = io.StringIO(), io.StringIO()
    with pytest.raises(CommandError) as failed:
        call_command("trajectory_audit", "--project", pid, stdout=out, stderr=err)
    assert failed.value.returncode == 4
    report = json.loads(out.getvalue())
    assert report["status"] == "error" and report["reason"] == reason
    assert report["mode"] == "project" and report["complete"] is False
    shown = [out.getvalue(), err.getvalue(), str(failed.value), caplog.text]
    shown += capsys.readouterr()
    for value in shown:
        assert pid not in value and sentinel not in value


def test_error_keeps_the_counts_read_so_far(monkeypatch):
    fail = ServerException("limit", code=ErrorCodes.TOO_MANY_BYTES)
    fake = FakeProject(spans=(5, 4, 1), fail=fail, fail_on="AS window_day")
    _fake_driver(monkeypatch, fake)
    code, report = _audit_project(str(uuid.uuid4()))
    assert code == 4, report
    assert (report["status"], report["reason"]) == ("error", "clickhouse_limit")
    assert report["span_rows_max_replica"] == 5
    assert report["deleted_rows_max_replica"] == 1


@pytest.mark.parametrize(
    "args",
    [
        ("--project", "not-a-project-{secret}"),
        ("--project", "{secret}"),
        ("--project", ""),
        ("--project", "{pid}", "--since", "2000-01-01T00:00:00"),
        ("--max-spans", "5"),
        ("--project", "{pid}", "--max-spans", "0"),
    ],
)
def test_usage_errors_exit_2_without_echoing_the_value(monkeypatch, args):
    """An invalid --project, --since with --project, and --max-spans misuse
    exit 2 before any client opens; no value is echoed."""
    pid, secret = str(uuid.uuid4()), uuid.uuid4().hex[:12]
    argv = [arg.format(pid=pid, secret=secret) for arg in args]
    monkeypatch.setattr(lifecycle, "open_project_executor", _refuse("ClickHouse"))
    monkeypatch.setattr(lifecycle, "open_executor", _refuse("ClickHouse"))
    out, err = io.StringIO(), io.StringIO()
    with pytest.raises(CommandError) as refused:
        call_command("trajectory_audit", *argv, stdout=out, stderr=err)
    assert refused.value.returncode == 2
    assert json.loads(out.getvalue()) == USAGE_REFUSED
    for text in (out.getvalue(), err.getvalue(), str(refused.value)):
        assert pid not in text and secret not in text


def test_output_never_holds_the_project_a_scope_or_a_hash(monkeypatch):
    """Sentinel project, scope and hash values never reach the output."""
    pid = str(uuid.uuid4())
    scope, digest = f"scope-{uuid.uuid4().hex}", uuid.uuid4().hex
    day = date(2026, 12, 1)
    fake = FakeProject(
        spans=(1, 1, 0),
        windows=[(day, 1, 1)],
        refs={day: [(scope, digest, 10), ("__project__", digest, 10)]},
    )
    _fake_driver(monkeypatch, fake)
    out = io.StringIO()
    with pytest.raises(CommandError) as found:
        call_command("trajectory_audit", "--project", pid, stdout=out)
    assert found.value.returncode == 1
    report = json.loads(out.getvalue())
    assert (report["reference_keys"], report["missing"]) == (2, 2)
    for value in (pid, scope, digest):
        assert value not in out.getvalue() and value not in str(found.value)


def test_item_lookups_carry_only_the_window_keys(monkeypatch):
    """Each item lookup names only keys referenced in the day being read, at
    most PROJECT_KEYS_PER_LOOKUP of them, never every item of a scope."""
    monkeypatch.setattr(lifecycle, "PROJECT_KEYS_PER_LOOKUP", 2)
    newer, older = date(2026, 12, 2), date(2026, 12, 1)
    refs = {
        newer: [("s1", "a", 10), ("s1", "b", 10), ("__project__", "t", 10)],
        older: [("s2", "c", 10)],
    }
    referenced = [row for rows in refs.values() for row in rows]
    # Items in the same scopes that no span of either day points at.
    unreferenced = [("__project__", f"x{n}", 10) for n in range(5)]
    fake = FakeProject(
        spans=(4, 4, 0),
        windows=[(older, 1, 1), (newer, 3, 3)],
        refs=refs,
        items=referenced + unreferenced + [("s1", "z", 10)],
    )
    _fake_driver(monkeypatch, fake)
    code, report = _audit_project(str(uuid.uuid4()))
    assert code == 0, report
    assert (report["reference_keys"], report["missing"]) == (4, 0)
    # (day being read, keys asked for) of each lookup, in order.
    lookups = []
    day = None
    for sql, params, _settings in fake.calls:
        if "ARRAY JOIN" in sql:
            day = params["day"]
        elif "max(persisted_at)" in sql:
            assert "(scope_id, toString(item_hash)) IN %(keys)s" in sql, sql
            keys = set(params["keys"])
            assert set(params["scopes"]) == {scope for scope, _hash in keys}
            lookups.append((day, keys))
    assert lookups == [
        (newer, {("__project__", "t"), ("s1", "a")}),
        (newer, {("s1", "b")}),
        (older, {("s2", "c")}),
    ]


def test_missing_items_of_recent_spans_are_counted_apart(monkeypatch):
    """A missing key whose every reference that day is younger than
    AUDIT_SETTLE at the run's start counts as ``missing_unsettled``, which is
    not a violation: readers treat those items as not yet visible. A missing
    key with one older reference counts as ``missing``."""
    now = 100 * DAY_US
    fresh, old, edge = now - 60_000_000, now - HOUR_US, now - SETTLE_US
    day = date(2026, 12, 1)
    recent_only = FakeProject(
        now_us=now,
        spans=(3, 3, 0),
        windows=[(day, 3, 3)],
        refs={
            day: [
                ("s", "new", fresh, fresh),
                ("s", "edge", edge, edge),
                ("s", "kept", fresh, fresh),
            ]
        },
        items=[("s", "kept", fresh)],
    )
    _fake_driver(monkeypatch, recent_only)
    code, report = _audit_project(str(uuid.uuid4()))
    assert code == 0, report
    assert report["status"] == "ok" and report["complete"] is True
    assert report["reference_keys"] == 3
    assert (report["missing"], report["missing_unsettled"]) == (0, 2)
    assert report["violations"] == 0
    assert [sql for sql, _p, _s in recent_only.calls].count(SERVER_CLOCK) == 1

    mixed = FakeProject(
        now_us=now,
        spans=(3, 3, 0),
        windows=[(day, 3, 3)],
        refs={
            day: [
                ("s", "new", fresh, fresh),
                # A recent and an older reference: the older span's pointer
                # has dangled for longer than the settle window.
                ("s", "both", fresh, old),
                ("s", "gone", old, old),
            ]
        },
    )
    _fake_driver(monkeypatch, mixed)
    code, report = _audit_project(str(uuid.uuid4()))
    assert code == 1, report
    assert report["status"] == "violations"
    assert (report["missing"], report["missing_unsettled"]) == (2, 1)
    assert report["violations"] == 2


def test_driver_logs_hold_no_project_or_scope_id(monkeypatch, caplog):
    """The fake client logs each statement with its values at DEBUG, as the
    driver does. During a project run the driver's loggers are held at
    WARNING, so neither the project id nor a scope id is recorded, and their
    levels are restored afterwards."""
    pid, scope = str(uuid.uuid4()), f"scope-{uuid.uuid4().hex}"
    day = date(2026, 12, 1)
    caplog.set_level(logging.DEBUG)
    # Set on the emitting logger itself, which a pin on its parent alone
    # would not override.
    caplog.set_level(logging.DEBUG, logger=DRIVER_LOG.name)
    package_level = logging.getLogger("clickhouse_driver").level
    fake = FakeProject(
        spans=(1, 1, 0),
        windows=[(day, 1, 1)],
        refs={day: [(scope, "k1", 10)]},
        items=[(scope, "k1", 10)],
    )
    _fake_driver(monkeypatch, fake)
    code, report = _audit_project(pid)
    assert code == 0 and report["reference_keys"] == 1, report
    # The client was handed both values, so a DEBUG line would hold them.
    lookups = [p for sql, p, _s in fake.calls if "max(persisted_at)" in sql]
    assert lookups and lookups[0]["scopes"] == (scope,)
    assert any(p.get("project") == pid for _sql, p, _s in fake.calls)
    assert pid not in caplog.text and scope not in caplog.text
    assert DRIVER_LOG.level == logging.DEBUG
    assert logging.getLogger("clickhouse_driver").level == package_level
    # Outside a run the same logger records at DEBUG.
    DRIVER_LOG.debug("Query: %s", pid)
    assert pid in caplog.text


def test_absent_store_exits_0(monkeypatch):
    """No 040: ``absent``, exit 0, and no statement on a data table."""
    fake = FakeProject(present=False)
    _fake_driver(monkeypatch, fake)
    code, report = _audit_project(str(uuid.uuid4()))
    assert (code, report) == (0, {"mode": "project", "status": "absent"})
    assert not [sql for sql, _params, _s in fake.calls if "%(project)s" in sql]


def test_topology_refusal_exits_2(monkeypatch):
    """A topology the audit cannot read: ``refused``, exit 2."""
    fake = FakeProject(distributed=True)
    _fake_driver(monkeypatch, fake)
    code, report = _audit_project(str(uuid.uuid4()))
    assert code == 2
    assert report == {
        "mode": "project",
        "reason": "distributed_table",
        "status": "refused",
    }
    assert not [sql for sql, _params, _s in fake.calls if "%(project)s" in sql]


# ---------------------------------------------------------------------------
# Live ClickHouse, through the real project executor
# ---------------------------------------------------------------------------


def _route_project_executor(monkeypatch, database):
    """Point the real open_project_executor at ``database`` and record calls.

    Returns the list of ``(statement, params, settings)`` its client is sent.
    Call it inside the owned-database context, after conftest has proven the
    test server, so the client reaches that same server.
    """
    import clickhouse_driver

    from tracer.services.clickhouse import v2 as v2_package

    sent = []
    user = os.environ.get("CH25_USER") or os.environ.get("CH_USERNAME") or "default"
    password = os.environ.get("CH25_PASSWORD") or os.environ.get("CH_PASSWORD") or ""
    config = {
        "host": os.environ.get("CH25_HOST", "127.0.0.1"),
        "tcp_port": _ch_test_native_port().port,
        "user": user,
        "password": password,
        "database": database,
    }

    class RecordingClient(clickhouse_driver.Client):
        def execute(self, query, params=None, **kwargs):
            settings = dict(kwargs.get("settings") or {})
            sent.append((query, dict(params or {}), settings))
            return super().execute(query, params, **kwargs)

    monkeypatch.setattr(v2_package, "get_v2_config", lambda: dict(config))
    monkeypatch.setattr(clickhouse_driver, "Client", RecordingClient)
    monkeypatch.setattr(lifecycle, "open_executor", _refuse("the default executor"))
    return sent


@pytest.fixture
def live(monkeypatch):
    """``(store, sent)``: a private 002/024/040 store and the recorded calls of
    the project executor routed to it."""
    with _store() as store:
        # Without 020 the test spans table keeps 002's expiry rules, and both
        # tables collapse versions on merge: with merges stopped, old spans and
        # unmerged versions stay as inserted.
        store.client.execute("SYSTEM STOP MERGES spans")
        store.client.execute("SYSTEM STOP MERGES trajectory_items")
        _refuse_redis(monkeypatch)
        yield store, _route_project_executor(monkeypatch, store.database)


def _same_bucket_projects(store):
    """Two project ids whose items share one partition bucket.

    The bucket is computed in ClickHouse, as the items table computes it.
    """
    candidates = [str(uuid.uuid4()) for _ in range(40)]
    rows = store.client.execute(
        "SELECT x, modulo(cityHash64(toUUID(x)), 32) "
        "FROM (SELECT arrayJoin(%(ids)s) AS x)",
        {"ids": candidates},
    )
    by_bucket: dict[int, list[str]] = {}
    for value, bucket in rows:
        by_bucket.setdefault(int(bucket), []).append(str(value))
    pair = next(ids for ids in by_bucket.values() if len(ids) > 1)
    return pair[0], pair[1]


def _add_span_version(store, project, span_id, created_us, refs, *, version, deleted):
    """One version of one ``items_v1`` span, in its own insert and part."""
    store.client.execute(
        "INSERT INTO spans (project_id, id, trace_id, start_time, created_at, "
        "item_scope_id, input_item_hashes, payload_encoding, is_deleted, _version) "
        "SELECT toUUID(%(p)s), %(id)s, %(id)s, "
        "fromUnixTimestamp64Micro(toInt64(%(t)s), 'UTC'), "
        "fromUnixTimestamp64Micro(toInt64(%(t)s), 'UTC'), 'sess', %(refs)s, "
        "'items_v1', toUInt8(%(deleted)s), toUInt64(%(version)s)",
        {
            "p": project,
            "id": span_id,
            "t": created_us,
            "refs": list(refs),
            "deleted": deleted,
            "version": version,
        },
    )


@pytest.mark.integration
def test_project_audit_counts_only_its_own_project_in_a_shared_bucket(live):
    """Two projects in one bucket with spans on the same day. The other
    project points at an item that only the audited project holds: the audited
    project is ``ok`` with exactly its own counts, and the other project
    reports the reference missing."""
    store, sent = live
    now = store.now_us()
    pid, other = _same_bucket_projects(store)
    key, tool = _h(), _h()
    store.add_items(
        [
            (pid, "sess", key, now - 6 * HOUR_US),
            (pid, "__project__", tool, now - DAY_US),
            (other, "sess", _h(), now - 6 * HOUR_US),
        ]
    )
    created = now - 5 * HOUR_US
    store.add_spans(
        [
            {
                "project": pid,
                "created_us": created,
                "scope": "sess",
                "inputs": [key],
                "tools": ["p:" + tool],
            },
            {
                "project": other,
                "created_us": created,
                "scope": "sess",
                "inputs": [key],
            },
        ]
    )
    code, report = _audit_project(pid)
    assert code == 0, report
    assert report == {
        "mode": "project",
        "status": "ok",
        "complete": True,
        "replicas": 1,
        "windows_total": 1,
        "windows_read": 1,
        "span_rows_max_replica": 1,
        "span_rows_min_replica": 1,
        "items_v1_rows_max_replica": 1,
        "deleted_rows_max_replica": 0,
        "reference_keys": 2,
        "missing": 0,
        "missing_unsettled": 0,
        "stale": 0,
        "violations": 0,
        "item_rows_max_replica": 2,
        "item_keys": 2,
        "trace_rows_max_replica": None,
        "elapsed_s": report["elapsed_s"],
    }
    _check_sent(sent, pid)

    sent.clear()
    code, report = _audit_project(other)
    assert code == 1, report
    assert report["status"] == "violations" and report["missing"] == 1
    assert (report["reference_keys"], report["item_rows_max_replica"]) == (1, 1)
    assert report["span_rows_max_replica"] == 1
    _check_sent(sent, other)


@pytest.mark.integration
def test_project_audit_reads_the_full_history(live):
    """A missing reference in a span 400 days old is found (the default audit
    looks at two days only)."""
    store, sent = live
    now = store.now_us()
    pid, key = str(uuid.uuid4()), _h()
    store.add_items([(pid, "sess", key, now - 2 * HOUR_US)])
    store.add_spans(
        [
            {
                "project": pid,
                "created_us": now - 400 * DAY_US,
                "scope": "sess",
                "inputs": [_h()],
            },
            {
                "project": pid,
                "created_us": now - HOUR_US,
                "scope": "sess",
                "inputs": [key],
            },
        ]
    )
    code, report = _audit_project(pid)
    assert code == 1, report
    assert report["status"] == "violations" and report["complete"] is True
    assert (report["missing"], report["stale"]) == (1, 0)
    assert (report["windows_total"], report["windows_read"]) == (2, 2)
    _check_sent(sent, pid)


@pytest.mark.integration
def test_project_audit_counts_an_over_age_item(live):
    """An item persisted 4 days before the span that references it."""
    store, sent = live
    now = store.now_us()
    pid, key = str(uuid.uuid4()), _h()
    store.add_items([(pid, "sess", key, now - 4 * DAY_US - 2 * HOUR_US)])
    store.add_spans(
        [
            {
                "project": pid,
                "created_us": now - 2 * HOUR_US,
                "scope": "sess",
                "inputs": [key],
            }
        ]
    )
    code, report = _audit_project(pid)
    assert code == 1, report
    assert (report["stale"], report["missing"]) == (1, 0)
    _check_sent(sent, pid)


@pytest.mark.integration
def test_project_audit_counts_deleted_and_unmerged_versions(live):
    """References held only by an ``is_deleted = 1`` span or by an older,
    unmerged version of a span are counted."""
    store, sent = live
    now = store.now_us()
    pid, current, older, removed = str(uuid.uuid4()), _h(), _h(), _h()
    store.add_items([(pid, "sess", current, now - 2 * HOUR_US)])
    created = now - HOUR_US
    _add_span_version(store, pid, "span-a", created, [older], version=1, deleted=0)
    _add_span_version(store, pid, "span-a", created, [current], version=2, deleted=0)
    _add_span_version(store, pid, "span-b", created, [removed], version=1, deleted=1)
    code, report = _audit_project(pid)
    assert code == 1, report
    assert report["span_rows_max_replica"] == 3
    assert report["deleted_rows_max_replica"] == 1
    assert (report["reference_keys"], report["missing"]) == (3, 2)
    _check_sent(sent, pid)


@pytest.mark.integration
def test_project_audit_follows_envelope_and_project_scope_refs(live):
    """An envelope ``sh`` ref maps to the span's item scope and a ``p:`` tool
    ref to the project scope, as _span_refs maps them: both missing, then both
    present once the items are stored."""
    store, sent = live
    now = store.now_us()
    pid, shape, tool = str(uuid.uuid4()), _h(), _h()
    store.add_spans(
        [
            {
                "project": pid,
                "created_us": now - 3 * HOUR_US,
                "scope": "sess",
                "tools": ["p:" + tool],
                "envelope": json.dumps({"in": {"sh": shape}}),
            }
        ]
    )
    code, report = _audit_project(pid)
    assert code == 1 and report["missing"] == 2, report
    store.add_items(
        [
            (pid, "sess", shape, now - 4 * HOUR_US),
            (pid, "__project__", tool, now - 4 * HOUR_US),
        ]
    )
    code, report = _audit_project(pid)
    assert code == 0 and report["status"] == "ok", report
    assert report["reference_keys"] == 2
    _check_sent(sent, pid)


@pytest.mark.integration
def test_project_audit_maps_a_prefixed_envelope_shape_to_the_project_scope(live):
    """The collector writes a project-scope shape as ``"sh": "p:<hash>"``. It
    is looked up under ``__project__``: a copy under the span's own scope does
    not count, and the copy under ``__project__`` does."""
    store, sent = live
    now = store.now_us()
    pid, shape = str(uuid.uuid4()), _h()
    store.add_spans(
        [
            {
                "project": pid,
                "created_us": now - 3 * HOUR_US,
                "scope": "sess",
                "envelope": json.dumps({"in": {"sh": "p:" + shape}}),
            }
        ]
    )
    store.add_items([(pid, "sess", shape, now - 4 * HOUR_US)])
    code, report = _audit_project(pid)
    assert code == 1, report
    assert (report["reference_keys"], report["missing"]) == (1, 1)
    store.add_items([(pid, "__project__", shape, now - 4 * HOUR_US)])
    code, report = _audit_project(pid)
    assert code == 0 and report["status"] == "ok", report
    assert (report["reference_keys"], report["missing"]) == (1, 0)
    _check_sent(sent, pid)


@pytest.mark.integration
def test_project_audit_skips_a_bare_project_prefix(live):
    """A ``p:`` ref with an empty hash, as a tool ref or as a shape, is
    skipped, as readers skip an empty hash: it is not a missing reference."""
    store, sent = live
    now = store.now_us()
    pid, key = str(uuid.uuid4()), _h()
    store.add_items([(pid, "sess", key, now - 3 * HOUR_US)])
    store.add_spans(
        [
            {
                "project": pid,
                "created_us": now - 2 * HOUR_US,
                "scope": "sess",
                "inputs": [key],
                "tools": ["p:"],
                "envelope": json.dumps({"out": {"sh": "p:"}}),
            }
        ]
    )
    code, report = _audit_project(pid)
    assert code == 0 and report["status"] == "ok", report
    assert (report["reference_keys"], report["missing"]) == (1, 0)
    _check_sent(sent, pid)


@pytest.mark.integration
def test_default_audit_skips_a_bare_project_prefix():
    """The default audit skips the same bare ``p:`` refs: they are not a
    missing reference."""
    with _store() as store:
        now = store.now_us()
        pid, key = str(uuid.uuid4()), _h()
        store.add_items([(pid, "sess", key, now - 3 * HOUR_US)])
        store.add_spans(
            [
                {
                    "project": pid,
                    "created_us": now - 2 * HOUR_US,
                    "scope": "sess",
                    "inputs": [key],
                    "tools": ["p:"],
                    "envelope": json.dumps({"out": {"sh": "p:"}}),
                }
            ]
        )
        report = lifecycle.run_audit(execute=store.execute)
    assert report["status"] == "ok", report
    assert (report["references"], report["missing"]) == (1, 0)
    _assert_select_only(store.statements)


@pytest.mark.integration
def test_project_audit_counts_recent_missing_items_apart(live):
    """A span written a minute ago whose item is not stored (yet) is counted
    as ``missing_unsettled``, not as a violation, so the project stays
    ``ok``."""
    store, sent = live
    now = store.now_us()
    pid, key = str(uuid.uuid4()), _h()
    store.add_items([(pid, "sess", key, now - 3 * HOUR_US)])
    store.add_spans(
        [
            {
                "project": pid,
                "created_us": now - 60_000_000,
                "scope": "sess",
                "inputs": [_h()],
            },
            {
                "project": pid,
                "created_us": now - 2 * HOUR_US,
                "scope": "sess",
                "inputs": [key],
            },
        ]
    )
    code, report = _audit_project(pid)
    assert code == 0 and report["status"] == "ok", report
    assert report["reference_keys"] == 2
    assert (report["missing"], report["missing_unsettled"]) == (0, 1)
    assert report["violations"] == 0
    _check_sent(sent, pid)


@pytest.mark.integration
def test_project_audit_counts_match_what_was_stored(live):
    """A clean project beside another one in its bucket and day: ``ok``, and
    the span, item and trace counts are exactly the project's own rows,
    unmerged copies included."""
    from tracer.tests.test_openrouter_broadcast_list_rollups_ch25 import _TRACES_DDL

    store, sent = live
    store.client.execute(_TRACES_DDL)
    now = store.now_us()
    pid, other = _same_bucket_projects(store)
    key, tool, spare = _h(), _h(), _h()
    store.add_items(
        [
            (pid, "sess", key, now - 6 * HOUR_US),
            (pid, "__project__", tool, now - DAY_US),
            (pid, "sess-2", spare, now - 6 * HOUR_US),
            (other, "sess", key, now - 6 * HOUR_US),
        ]
    )
    # A second, unmerged copy of one key: one more row, not one more key.
    store.add_items([(pid, "sess", key, now - 5 * HOUR_US)])
    created = now - 4 * HOUR_US
    store.add_spans(
        [
            {
                "project": pid,
                "created_us": created,
                "scope": "sess",
                "inputs": [key],
                "tools": ["p:" + tool],
            },
            {"project": pid, "created_us": created, "encoding": "inline"},
            {
                "project": other,
                "created_us": created,
                "scope": "sess",
                "inputs": [key],
            },
        ]
    )
    store.client.execute(
        "INSERT INTO traces (id, project_id, _version) VALUES",
        [(str(uuid.uuid4()), project, 1) for project in (pid, pid, other)],
    )
    before = store.items()
    code, report = _audit_project(pid)
    assert code == 0, report
    assert report == {
        "mode": "project",
        "status": "ok",
        "complete": True,
        "replicas": 1,
        "windows_total": 1,
        "windows_read": 1,
        "span_rows_max_replica": 2,
        "span_rows_min_replica": 2,
        "items_v1_rows_max_replica": 1,
        "deleted_rows_max_replica": 0,
        "reference_keys": 2,
        "missing": 0,
        "missing_unsettled": 0,
        "stale": 0,
        "violations": 0,
        "item_rows_max_replica": 4,
        "item_keys": 3,
        "trace_rows_max_replica": 2,
        "elapsed_s": report["elapsed_s"],
    }
    assert store.items() == before
    _check_sent(sent, pid)


@pytest.mark.integration
def test_project_audit_reads_every_replica(monkeypatch):
    """On replicated tables every read on a data table goes through
    clusterAllReplicas with skip_unavailable_shards = 0. CI_CLUSTER has one
    replica, so this proves the replicated path is taken, not multi-replica
    correctness."""
    with _ch_test_owned_database("test_traj_aud_repl_") as database:
        with _ch_test_native_client(database=database) as client:
            assert _cluster_hosts(client, CI_CLUSTER) == 1, (
                f"{CI_CLUSTER} is missing from system.clusters; it comes from "
                ".ci/clickhouse-test-config.xml"
            )
            _create_replicated_tables(client, database)
            store = Store(client, database)
            sent = _route_project_executor(monkeypatch, database)
            now = store.now_us()
            pid, key = str(uuid.uuid4()), _h()
            store.add_items([(pid, "sess", key, now - 2 * HOUR_US)])
            store.add_spans(
                [
                    {
                        "project": pid,
                        "created_us": now - HOUR_US,
                        "scope": "sess",
                        "inputs": [key],
                    }
                ]
            )
            with override_settings(FI_TRAJECTORY_CH_CLUSTER=CI_CLUSTER):
                code, report = _audit_project(pid)
    assert code == 0, report
    assert report["status"] == "ok" and report["replicas"] == 1
    assert (report["span_rows_max_replica"], report["span_rows_min_replica"]) == (1, 1)
    assert (report["reference_keys"], report["item_rows_max_replica"]) == (1, 1)
    assert report["trace_rows_max_replica"] is None
    _check_sent(sent, pid, replicated=True)


@pytest.mark.integration
def test_project_executor_is_refused_a_write(live):
    """ClickHouse itself refuses a write sent through the project executor
    (readonly = 2), beyond what the source checks show."""
    store, sent = live
    pid = str(uuid.uuid4())
    execute, close = lifecycle.open_project_executor()
    try:
        assert execute("SELECT 1") == [(1,)]
        with pytest.raises(ServerException) as refused:
            execute(
                "INSERT INTO spans (project_id, id, trace_id, start_time, "
                "created_at) SELECT toUUID(%(p)s), 'w', 'w', now64(6, 'UTC'), "
                "now64(6, 'UTC')",
                {"p": pid},
            )
    finally:
        close()
    assert lifecycle.clickhouse_error_reason(refused.value) == "readonly_refused"
    assert sent and all(settings["readonly"] == 2 for _q, _p, settings in sent)
    rows = store.client.execute(
        "SELECT count() FROM spans WHERE project_id = toUUID(%(p)s)", {"p": pid}
    )
    assert rows == [(0,)]


@pytest.mark.integration
def test_project_audit_absent_without_trajectory_items(monkeypatch):
    """On a live store without 040: ``absent`` and exit 0."""
    with _store(PRE040_FILES) as pre040:
        sent = _route_project_executor(monkeypatch, pre040.database)
        code, report = _audit_project(str(uuid.uuid4()))
    assert (code, report) == (0, {"mode": "project", "status": "absent"})
    _check_sent(sent, None)


@pytest.mark.integration
def test_project_audit_reports_items_without_spans(live):
    """A project with items but no span rows: ``ok`` with no window, and the
    item counts reported."""
    store, sent = live
    now = store.now_us()
    pid = str(uuid.uuid4())
    store.add_items(
        [
            (pid, "sess", _h(), now - DAY_US),
            (pid, "__project__", _h(), now - HOUR_US),
        ]
    )
    code, report = _audit_project(pid)
    assert code == 0 and report["status"] == "ok", report
    assert (report["windows_total"], report["span_rows_max_replica"]) == (0, 0)
    assert (report["item_rows_max_replica"], report["item_keys"]) == (2, 2)
    _check_sent(sent, pid)


@pytest.mark.integration
def test_project_audit_stops_at_the_window_key_cap(live, monkeypatch):
    """More distinct keys in one day than the cap: ``partial``, exit 3."""
    store, sent = live
    monkeypatch.setattr(lifecycle, "PROJECT_WINDOW_KEY_CAP", 2)
    now = store.now_us()
    pid = str(uuid.uuid4())
    store.add_spans(
        [
            {
                "project": pid,
                "created_us": now - HOUR_US,
                "scope": "sess",
                "inputs": [_h(), _h(), _h()],
            }
        ]
    )
    code, report = _audit_project(pid)
    assert code == 3, report
    assert report["status"] == "partial" and report["complete"] is False
    assert (report["windows_total"], report["windows_read"]) == (1, 0)
    _check_sent(sent, pid)


@pytest.mark.integration
def test_project_audit_stops_when_the_run_budget_is_spent(live, monkeypatch):
    store, sent = live
    monkeypatch.setattr(lifecycle, "PROJECT_RUN_BUDGET_S", 0)
    now = store.now_us()
    pid, key = str(uuid.uuid4()), _h()
    store.add_items([(pid, "sess", key, now - 2 * HOUR_US)])
    store.add_spans(
        [
            {
                "project": pid,
                "created_us": now - HOUR_US,
                "scope": "sess",
                "inputs": [key],
            }
        ]
    )
    code, report = _audit_project(pid)
    assert code == 3, report
    assert (report["windows_total"], report["windows_read"]) == (1, 0)
    assert report["span_rows_max_replica"] == 1
    _check_sent(sent, pid)


@pytest.mark.integration
def test_zero_start_time_adds_one_window(live):
    """A span stored with start_time 1970-01-01 (a zero OTel timestamp) adds
    one window, read last, not one window per day since 1970."""
    store, sent = live
    now = store.now_us()
    pid, old, new = str(uuid.uuid4()), _h(), _h()
    store.add_items(
        [
            (pid, "sess", old, now - HOUR_US),
            (pid, "sess", new, now - HOUR_US),
        ]
    )
    store.add_spans(
        [
            {"project": pid, "created_us": 0, "scope": "sess", "inputs": [old]},
            {
                "project": pid,
                "created_us": now - 2 * HOUR_US,
                "scope": "sess",
                "inputs": [new],
            },
        ]
    )
    code, report = _audit_project(pid)
    assert code == 0, report
    assert (report["windows_total"], report["windows_read"]) == (2, 2)
    assert report["reference_keys"] == 2
    days = _days_read(sent)
    assert len(days) == 2 and days[-1] == date(1970, 1, 1)
    _check_sent(sent, pid)
