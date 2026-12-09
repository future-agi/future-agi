"""Cheap teardown for transactional tests. pytest.ini loads this as a plugin.

Django ends every ``transaction=True`` test with ``flush``: one TRUNCATE of
every table, then ``post_migrate``, which writes the content types, the
permissions and the other seed rows again. Here the first teardown in a
process still does that, and the rows it leaves become the baseline. Later
teardowns delete what the test wrote and keep the baseline rows: no TRUNCATE,
no signal. A teardown that cannot reach the baseline that way runs the full
flush, which is always correct.

pytest imports this module before Django settings exist, so Django is
imported inside the functions.
"""

from __future__ import annotations

import json
import os
import statistics
import time
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from unittest import mock

import pytest

if TYPE_CHECKING:
    from django.db.backends.base.base import BaseDatabaseWrapper
    from django.test import TransactionTestCase

# A DELETE reads every page a table still holds, dead rows included. Above
# this total the full flush is cheaper, and its TRUNCATE gives the pages back.
MAX_DELETE_BYTES = 32 * 1024 * 1024

# Every table the flush reaches: Django's own, and each table with a foreign
# key into one of them, which TRUNCATE ... CASCADE empties too.
_TABLES_SQL = """
WITH RECURSIVE reached(id) AS (
    SELECT to_regclass(quote_ident(name))::oid FROM unnest(%s::text[]) AS name
  UNION
    SELECT fk.conrelid
    FROM pg_constraint AS fk JOIN reached ON fk.confrelid = reached.id
    WHERE fk.contype = 'f'
)
SELECT c.oid::regclass::text, c.relkind::text, pg_relation_size(c.oid::regclass)
FROM pg_class AS c JOIN reached ON c.oid = reached.id
ORDER BY 1
"""

_USED_SQL = """
SELECT name, pg_relation_size(to_regclass(name)) FROM unnest(%s::text[]) AS name
"""

# Deletes the rows the baseline does not hold and returns how many rows stay.
_KEEP_SEED_SQL = """
WITH gone AS (
    DELETE FROM {table} AS each_row
    WHERE md5(each_row::text) NOT IN (SELECT unnest(%s::text[]))
    RETURNING 1
)
SELECT (SELECT count(*) FROM {table}) - (SELECT count(*) FROM gone)
"""


@dataclass(frozen=True)
class Baseline:
    """The rows one full flush left in a database."""

    tables: tuple[str, ...]  # every table the flush reaches, as SQL names
    seed: dict[str, frozenset[str]]  # table -> md5 of each row post_migrate wrote


class _SeedRowsChanged(Exception):
    pass


def take_baseline(connection: BaseDatabaseWrapper) -> Baseline | None:
    """Record what a full flush just left. None: this database keeps the full flush."""
    if connection.vendor != "postgresql":
        return None
    with connection.cursor() as cursor:
        # session_replication_role (see fast_flush) is a superuser setting.
        cursor.execute("SHOW is_superuser")
        if cursor.fetchone()[0] != "on":
            return None
        names = connection.introspection.django_table_names(
            only_existing=True, include_views=False
        )
        cursor.execute(_TABLES_SQL, [names])
        tables = cursor.fetchall()
        # A partitioned table has size 0, so its rows would go unseen.
        if any(kind != "r" for _, kind, _ in tables):
            return None
        seed = {}
        for table, _, size in tables:
            if not size:
                continue
            cursor.execute(f"SELECT md5(each_row::text) FROM {table} AS each_row")
            rows = cursor.fetchall()
            hashes = frozenset(row[0] for row in rows)
            if len(hashes) != len(rows):
                return None  # duplicate rows: a hash set cannot describe them
            if hashes:
                seed[table] = hashes
    return Baseline(tuple(table for table, _, _ in tables), seed)


def fast_flush(connection: BaseDatabaseWrapper, baseline: Baseline) -> str | None:
    """Delete what a test wrote, down to ``baseline``.

    Return None when the database holds exactly the baseline rows again.
    Otherwise return the reason: nothing was changed, and the caller runs the
    full flush.
    """
    from django.contrib.contenttypes.models import ContentType
    from django.db import transaction

    with connection.cursor() as cursor:
        cursor.execute(_USED_SQL, [list(baseline.tables)])
        used = {name: size for name, size in cursor.fetchall() if size}
    if not baseline.seed.keys() <= used.keys():
        return "a seed table was emptied"
    if sum(used.values()) > MAX_DELETE_BYTES:
        return "the tables are too large to delete from"
    if not used:
        return None
    try:
        with transaction.atomic(using=connection.alias), connection.cursor() as cursor:
            # No foreign-key triggers: one DELETE per table, in any order.
            cursor.execute("SET LOCAL session_replication_role = replica")
            # TRUNCATE waited for a writer that was still inside a transaction.
            # A DELETE alone would not see that writer's rows.
            cursor.execute(f"LOCK TABLE {', '.join(used)} IN EXCLUSIVE MODE")
            for table in used:
                hashes = baseline.seed.get(table)
                if hashes is None:
                    cursor.execute(f"DELETE FROM {table}")
                    continue
                cursor.execute(_KEEP_SEED_SQL.format(table=table), [list(hashes)])
                if cursor.fetchone()[0] != len(hashes):
                    raise _SeedRowsChanged
    except _SeedRowsChanged:
        return "a seed row was changed or deleted"
    # post_migrate did this on every flush; a test may have cached a content
    # type whose row is now deleted.
    ContentType.objects.clear_cache()
    return None


_baselines: dict[str, Baseline | None] = {}
_outcomes: Counter[str] = Counter()
_seconds: list[float] = []


def _teardown(
    case: TransactionTestCase, full_flush: Callable[[TransactionTestCase], None]
) -> None:
    """``TransactionTestCase._fixture_teardown`` for the test session."""
    from django.db import DatabaseError, connections

    started = time.perf_counter()
    aliases = list(case._databases_names(include_mirrors=False))
    # These two flush without post_migrate, so they leave another state.
    plain = case.available_apps is None and not case.serialized_rollback

    def fast(alias: str) -> str | None:
        baseline = _baselines.get(alias)
        if baseline is None:
            return "no baseline"
        try:
            return fast_flush(connections[alias], baseline)
        except DatabaseError as error:
            # Rolled back. The full flush is always correct, and the session
            # summary shows this reason.
            return f"{type(error).__name__}: {error}".splitlines()[0][:120]

    # reset_sequences moved every sequence back to 1 in setup, below the ids
    # the seed rows hold. The full flush writes the seed rows again from there.
    if not plain or case.reset_sequences:
        why: str | None = "the test asked for it"
    else:
        why = next(filter(None, map(fast, aliases)), None)
    if why is not None:
        full_flush(case)
        for alias in aliases:
            _baselines[alias] = take_baseline(connections[alias]) if plain else None
    _outcomes[why or "fast"] += 1
    _seconds.append(time.perf_counter() - started)


# --- Shadow mode: the measuring run only. -----------------------------------
# Each teardown tries the fast path, checks its result against per-table row
# counts, then runs the full flush in two timed halves.

_shadow: list[dict[str, Any]] = []


def _row_counts(connection: BaseDatabaseWrapper, baseline: Baseline) -> dict[str, int]:
    sql = " UNION ALL ".join(
        f"SELECT {index}, count(*) FROM {table}"
        for index, table in enumerate(baseline.tables)
    )
    with connection.cursor() as cursor:
        cursor.execute(sql)
        return {
            baseline.tables[index]: rows for index, rows in cursor.fetchall() if rows
        }


def _differs_from(connection: BaseDatabaseWrapper, baseline: Baseline) -> list[str]:
    """The tables that are not at the baseline, by a path fast_flush does not use."""
    wrong = [t for t in _row_counts(connection, baseline) if t not in baseline.seed]
    with connection.cursor() as cursor:
        for table, hashes in baseline.seed.items():
            cursor.execute(f"SELECT md5(each_row::text) FROM {table} AS each_row")
            if sorted(row[0] for row in cursor.fetchall()) != sorted(hashes):
                wrong.append(table)
    return wrong


class _StatementCount:
    statements = 0

    def __call__(self, execute, sql, params, many, context):
        self.statements += 1
        return execute(sql, params, many, context)


def _shadow_teardown(
    case: TransactionTestCase, full_flush: Callable[[TransactionTestCase], None]
) -> None:
    from django.core.management import call_command
    from django.core.management.sql import emit_post_migrate_signal
    from django.db import connections

    aliases = list(case._databases_names(include_mirrors=False))
    if (
        case.available_apps is not None
        or case.serialized_rollback
        or case.reset_sequences
    ):
        full_flush(case)
        for alias in aliases:
            _baselines[alias] = None
        return
    for alias in aliases:
        connection = connections[alias]
        row: dict[str, Any] = {"test": os.environ.get("PYTEST_CURRENT_TEST", "")}
        baseline = _baselines.get(alias)
        if baseline is not None:
            try:
                counts = _row_counts(connection, baseline)
                row["tables"] = len(counts.keys() - baseline.seed.keys())
                row["rows"] = sum(counts.values()) - sum(
                    map(len, baseline.seed.values())
                )
                started = time.perf_counter()
                row["fast"] = fast_flush(connection, baseline) or "fast"
                row["fast_s"] = time.perf_counter() - started
                if row["fast"] == "fast":
                    row["wrong"] = _differs_from(connection, baseline)
            except Exception as exc:  # the full flush below still cleans up
                row["error"] = repr(exc)[:300]
        started = time.perf_counter()
        call_command(
            "flush",
            verbosity=0,
            interactive=False,
            database=alias,
            reset_sequences=False,
            allow_cascade=True,
            inhibit_post_migrate=True,
        )
        row["truncate_s"] = time.perf_counter() - started
        count = _StatementCount()
        started = time.perf_counter()
        with connection.execute_wrapper(count):
            emit_post_migrate_signal(0, False, alias)
        row["post_migrate_s"] = time.perf_counter() - started
        row["statements"] = count.statements
        try:
            _baselines[alias] = take_baseline(connection)
        except Exception as exc:
            _baselines[alias] = None
            row["baseline_error"] = repr(exc)[:300]
        if _baselines[alias] is None:
            row.setdefault("fast", "no baseline")
        _shadow.append(row)


def _spread(values: list[float]) -> dict[str, float]:
    ordered = sorted(values)
    return {
        "n": len(ordered),
        "p10": round(ordered[len(ordered) // 10], 4),
        "p50": round(statistics.median(ordered), 4),
        "p90": round(ordered[len(ordered) * 9 // 10], 4),
        "sum": round(sum(ordered), 2),
    }


def _shadow_summary() -> dict[str, Any]:
    def spread(key: str) -> dict[str, float] | None:
        values = [row[key] for row in _shadow if key in row]
        return _spread(values) if values else None

    return {
        "teardowns": len(_shadow),
        "truncate_s": spread("truncate_s"),
        "post_migrate_s": spread("post_migrate_s"),
        "statements": spread("statements"),
        "fast_s": spread("fast_s"),
        "tables": spread("tables"),
        "rows": spread("rows"),
        "fast": Counter(row.get("fast", "not tried") for row in _shadow),
        "wrong": [(r["test"], r["wrong"][:5]) for r in _shadow if r.get("wrong")][:5],
        "errors": [
            (r["test"], r.get("error") or r["baseline_error"])
            for r in _shadow
            if "error" in r or "baseline_error" in r
        ][:5],
    }


# -----------------------------------------------------------------------------


@pytest.fixture(autouse=True, scope="session")
def _fast_transactional_teardown() -> Iterator[None]:
    from django.test import TransactionTestCase

    full_flush = TransactionTestCase._fixture_teardown

    def teardown(case: TransactionTestCase) -> None:
        _shadow_teardown(case, full_flush)

    with mock.patch.object(TransactionTestCase, "_fixture_teardown", teardown):
        yield


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    if _shadow:
        terminalreporter.write_line(
            "fast_flush_shadow " + json.dumps(_shadow_summary())
        )
    if _seconds:
        summary = {
            "teardowns": dict(_outcomes),
            "median_s": round(statistics.median(_seconds), 4),
            "total_s": round(sum(_seconds), 2),
        }
        terminalreporter.write_line("fast_flush " + json.dumps(summary))
